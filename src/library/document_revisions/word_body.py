"""In-memory Word body copy shared by Office ingest and the isolated source reader."""

import io
import re
from zipfile import ZIP_DEFLATED, ZipFile

_OPC_REL = "{http://schemas.openxmlformats.org/package/2006/relationships}Relationship"


def _word_with_null_side_image_unlinked(data):
    """Repair only the missing NULL image edge in a verified excluded story."""
    from docx.opc.constants import RELATIONSHIP_TYPE as RT
    from docx.opc.packuri import PackURI
    from docx.oxml.ns import qn
    from lxml import etree

    def read_xml(package, part):
        return etree.fromstring(package.read(part), etree.XMLParser(resolve_entities=False, no_network=True))

    with ZipFile(io.BytesIO(data)) as package:
        names = set(package.namelist())
        required = {"_rels/.rels", "word/_rels/document.xml.rels", "word/document.xml"}
        if not required <= names or "word/NULL" in names:
            return data, set()
        roots = [rel for rel in read_xml(package, "_rels/.rels").iterchildren(_OPC_REL)
                 if rel.get("Type") == RT.OFFICE_DOCUMENT]
        if len(roots) != 1 or roots[0].get("TargetMode", "Internal") != "Internal" or not roots[0].get("Target"):
            return data, set()
        if PackURI.from_rel_ref("/", roots[0].get("Target")).membername != "word/document.xml":
            return data, set()
        main = read_xml(package, "word/document.xml")
        relationships = read_xml(package, "word/_rels/document.xml.rels")
        replacements = {}
        repaired_parts = set()
        for kind, reltype, tag in (("header", RT.HEADER, "hdr"), ("footer", RT.FOOTER, "ftr")):
            references = {node.get(qn("r:id")) for section in main.iter(qn("w:sectPr"))
                          for node in section.iterchildren(qn(f"w:{kind}Reference"))}
            for rel in relationships.iterchildren(_OPC_REL):
                rid, target = rel.get("Id"), rel.get("Target")
                if (not rid or rid not in references or rel.get("Type") != reltype
                        or rel.get("TargetMode", "Internal") != "Internal" or not target):
                    continue
                part = PackURI.from_rel_ref("/word", target)
                path = part.membername
                if (path in repaired_parts or not re.fullmatch(rf"word/{kind}[0-9]*\.xml", path)
                        or path not in names or part.rels_uri.membername not in names):
                    continue
                story = read_xml(package, path)
                if story.tag != qn(f"w:{tag}"):
                    continue
                image_refs = {node.get(qn("r:embed")) for node in story.iter(qn("a:blip"))}
                side_rels = read_xml(package, part.rels_uri.membername)
                for edge in list(side_rels.iterchildren(_OPC_REL)):
                    if (edge.get("Id") and edge.get("Id") in image_refs and edge.get("Type") == RT.IMAGE
                            and edge.get("TargetMode", "Internal") == "Internal" and edge.get("Target") == "NULL"):
                        side_rels.remove(edge)
                        replacements[part.rels_uri.membername] = etree.tostring(side_rels, encoding="UTF-8")
                        repaired_parts.add(path)
        if not replacements:
            return data, set()
        output = io.BytesIO()
        with ZipFile(output, "w", compression=ZIP_DEFLATED) as copy:
            for item in package.infolist():
                path = item.filename
                copy.writestr(path, replacements[path] if path in replacements else package.read(item))
        return output.getvalue(), repaired_parts


def word_without_headers_and_footers(data, *, repair_only=False):
    """Build an in-memory parser copy; keep the immutable original for citations."""
    from docx import Document
    from docx.opc.constants import RELATIONSHIP_TYPE as RT
    from docx.opc.part import XmlPart
    from docx.oxml.ns import qn
    from lxml import etree

    repaired_parts = set()
    if not repair_only:
        try:
            doc = Document(io.BytesIO(data))
        except KeyError as exc:
            if exc.args != ("There is no item named 'word/NULL' in the archive",):
                raise
            parser_copy, repaired_parts = _word_with_null_side_image_unlinked(data)
            if not repaired_parts:
                raise
            doc = Document(io.BytesIO(parser_copy))
    else:
        parser_copy, repaired_parts = _word_with_null_side_image_unlinked(data)
        if not repaired_parts:
            return data, False
        doc = Document(io.BytesIO(parser_copy))
    relationship_ids = [rid for rid, rel in doc.part.rels.items() if rel.reltype in (RT.HEADER, RT.FOOTER)]
    tags = {qn("w:headerReference"), qn("w:footerReference")}
    references = [node for section in doc.element.iter(qn("w:sectPr")) for node in section if node.tag in tags]
    if not relationship_ids and not references:
        return data, False
    side_images = {
        edge.target_part.partname
        for rid in relationship_ids if not doc.part.rels[rid].is_external
        for edge in doc.part.rels[rid].target_part.rels.values()
        if not edge.is_external and edge.reltype == RT.IMAGE
    }
    for node in references:
        node.getparent().remove(node)
    for rid in relationship_ids:
        del doc.part.rels[rid]
    if side_images:
        relationship_namespace = qn("r:id").split("}", 1)[0] + "}"
        deleted = (qn("w:del"), qn("w:moveFrom"))
        for part in list(doc.part.package.iter_parts()):
            edges = [rid for rid, rel in part.rels.items() if not rel.is_external and rel.reltype == RT.IMAGE
                     and rel.target_part.partname in side_images]
            if not edges or part.partname.ext != "xml":
                continue
            is_xml_part = isinstance(part, XmlPart)
            xml = part.element if is_xml_part else etree.fromstring(
                part.blob, etree.XMLParser(resolve_entities=False, no_network=True),
            )
            referenced = set()
            hidden = []
            for node in xml.iter():
                ids = {value for key, value in node.attrib.items() if key.startswith(relationship_namespace)
                       or key == "{urn:schemas-microsoft-com:office:office}relid"}.intersection(edges)
                if not ids:
                    continue
                if next(node.iterancestors(*deleted), None) is not None:
                    # Drop the hidden image reference even when a live use shares its rId.
                    hidden.append(node)
                else:
                    referenced.update(ids)
            for node in hidden:
                node.getparent().remove(node)
            if hidden and not is_xml_part:
                # Generic OPC parts (e.g. footnotes) store XML in their byte payload.
                part._blob = etree.tostring(xml, encoding="UTF-8", xml_declaration=True)
            for rid in edges:
                if rid not in referenced:
                    del part.rels[rid]
    # The writer follows remaining relationships, so header/footer-only assets
    # disappear while assets later needed by body/table/notes stay reachable.
    out = io.BytesIO()
    doc.save(out)
    if repaired_parts:
        # A part also reachable through a live, non-header relationship cannot be repaired this way.
        with ZipFile(out) as copy:
            if repaired_parts.intersection(copy.namelist()):
                raise ValueError("cannot exclude damaged Word header/footer from parser copy")
    return out.getvalue(), bool(repaired_parts)
