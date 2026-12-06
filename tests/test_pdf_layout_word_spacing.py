from library.pipelines.pdf_text import _extract_page_text


class ExtractedPage:
    def __init__(self, layout, plain):
        self.layout = layout
        self.plain = plain
        self.plain_reads = 0

    def extract_text(self, **options):
        if options:
            return self.layout
        self.plain_reads += 1
        return self.plain


def test_restore_only_spacing_supported_by_a_matching_plain_line():
    line = "Large language models are becoming a crucial building block"
    glued = line.replace(" ", "")
    page = ExtractedPage(glued + "\nAmount    18\n中文", line + "\nAmount 18\n中文")
    assert _extract_page_text(page) == line + "\nAmount | 18\n中文"
    assert page.plain_reads == 1
    assert _extract_page_text(ExtractedPage(glued, "Different source text")) == glued
    conflicting = line + "\n" + line.replace("Large language", "Largelanguage")
    assert _extract_page_text(ExtractedPage(glued, conflicting)) == glued


def test_normal_word_boundaries_do_not_trigger_a_second_extraction():
    page = ExtractedPage("Words already separated", "")
    assert _extract_page_text(page) == page.layout
    assert page.plain_reads == 0
