"""Owner-local discovery experiment. See docs/CATALOGUE_DISCOVERY.md.

No service connection. Model review of common words is a separate, optional
step; this program never sends names, paths or document text to a model.
"""

from __future__ import annotations

import argparse
import asyncio
import json
import math
import random
import re
from collections import Counter, defaultdict
from pathlib import Path, PurePosixPath

from library.share_index.connector import MAX_FILE_BYTES, SUPPORTED_SUFFIXES, valid_path
from library.share_index.extract import ExtractError, extract
from library.share_index.navigation import directory_label
from library.share_index.path_hints import VERSION as _VERSION
from library.share_index.path_hints import marker_number, norm, version_key
from library.source_catalog.manifest import Inventory, Item, SourceUnavailable


_WORD = re.compile(r"[\u3400-\u9fff]{2,}|[a-z]{3,}")
_TOKEN = re.compile(r"[a-z0-9]{3,}")


def tokens(value: str) -> set[str]:
    """Co-occurrence is evidence of a repeated token, not its business meaning."""
    return {s for s in _TOKEN.findall(norm(value)) if not s.isdecimal() and not s.isalpha()}


def endings(stem: str) -> list[str]:
    words = _WORD.findall(norm(stem))
    if not words:
        return []
    last = words[-1]
    if last.isascii():
        return [last] if len(last) <= 20 else []
    return [last[-n:] for n in range(2, min(8, len(last)) + 1)]


def load_inventory(inv: Inventory):
    generation, folders = inv.folders()
    with inv.connection() as db:
        db.execute("BEGIN")
        info = db.execute(
            "SELECT observed FROM binding WHERE published=?", (generation,)
        ).fetchone()
        if info is None:
            raise SourceUnavailable("Inventory changed before discovery")
        observed = info[0]
        files = [
            Item(path, False, size, int(modified))
            for path, size, modified in db.execute(
                "SELECT path,size,modified FROM items WHERE generation=? AND directory=0 ORDER BY path",
                (generation,),
            )
        ]
    inv.require_current(generation)
    if not files:
        raise SourceUnavailable("No published files")
    return generation, observed, len(folders) + 1, files


def partition(files: list[Item]):
    """Split whole branches. Copies of a document can still occur in both partitions."""
    levels = defaultdict(Counter)
    for item in files:
        parts = item.path.split("/")[:-1]
        for depth in range(1, len(parts) + 1):
            levels[depth]["/".join(parts[:depth])] += 1
    best, factor, prev = 0, 0, 1
    for depth, groups in sorted(levels.items()):
        supported = sum(n >= 10 for n in groups.values())
        if (
            sum(groups.values()) >= len(files) * 0.90
            and supported >= 5
            and supported / prev > factor
        ):
            best, factor = depth, supported / prev
        prev = max(1, supported)
    if not best:
        raise SourceUnavailable("Not enough independent branches for a holdout")
    groups = sorted(levels[best])
    random.Random(42).shuffle(groups)
    held = set(groups[::5])
    return best, groups, held


def branch(item: Item, depth: int) -> str:
    return "/".join(item.path.split("/")[:-1][:depth])


def directory_terms(files: list[Item], depth: int, held: set[str]):
    """Suggest recurrent leaf labels. Count distinct parents, not their file copies."""
    groups = defaultdict(set)
    parents = Counter()
    checks = Counter()
    seen = set()
    for item in files:
        folder, _, name = item.path.rpartition("/")
        if not folder or folder.count("/") < depth:
            continue
        label = directory_label(folder.rpartition("/")[2])
        if not re.fullmatch(r"[一-鿿]{2,10}", label):
            continue
        group = branch(item, depth)
        if group in held:
            if label in norm(name):
                checks[label] += 1
            continue
        if folder not in seen:
            seen.add(folder)
            groups[label].add(group)
            parents[label] += 1
    ordered = sorted(groups, key=lambda label: (-len(groups[label]), -parents[label], label))
    return {
        label: dict(branches=len(groups[label]), directories=parents[label], held_titles=checks[label])
        for label in ordered
        if len(groups[label]) >= 5
    }


def discover(files: list[Item]):
    depth, groups, held = partition(files)
    branch_codes = {g: tokens(g.rsplit("/", 1)[-1]) for g in groups}
    branch_frequency = Counter(t for codes in branch_codes.values() for t in codes)
    other_only = 0
    counts, scopes, folder_terms = Counter(), defaultdict(set), Counter()
    known, names, duplicates, versions = set(), Counter(), defaultdict(list), defaultdict(list)
    test = []
    token_counts = Counter()
    markers = ambiguous = shared = ungrouped = 0
    sibling_folders = defaultdict(list)
    both = conflicts = 0
    for item in files:
        path = PurePosixPath(item.path)
        name = norm(path.name)
        names[name] += 1
        if item.size:
            duplicates[(name, item.size)].append(item)
        key = version_key(item.path)
        if key:
            markers += 1
            (parent, title, suffix), number = key
            folder_marker = _VERSION.fullmatch(norm(path.parent.name))
            if folder_marker:
                both += 1
                if marker_number(folder_marker) == number:
                    sibling_folders[str(path.parent.parent), title, suffix].append((number, item))
                else:
                    conflicts += 1
            else:
                versions[parent, title, suffix].append((number, item))
        if len(path.parts) <= depth:
            ungrouped += 1
            continue
        group = branch(item, depth)
        title_tokens = tokens(path.stem)
        overlap = branch_codes[group] & title_tokens
        shared += bool(overlap)
        token_counts.update(overlap)
        if group in held:
            test.append(item)
            other_only += not overlap and any(t in branch_frequency for t in title_tokens)
            continue
        known.add(name)
        folder_terms.update(set(_WORD.findall(norm("/".join(path.parts[depth:-1])))))
        for term in endings(path.stem):
            counts[term] += 1
            scopes[term].add(group)
    # A longer phrase may account for almost all hits of a truncated tail.
    cutoff = max(10, math.ceil((len(files) - len(test) - ungrouped) * 0.001))
    candidates = {w for w, n in counts.items() if n >= cutoff and len(scopes[w]) >= 5}
    vocab = {
        w
        for w in candidates
        if not any(v != w and v.endswith(w) and counts[v] >= 0.90 * counts[w] for v in candidates)
    }
    same = [items for items in duplicates.values() if len(items) > 1]
    families = []
    for members in versions.values():
        labels = {v for v, _ in members}
        if len(labels) >= 2:
            families.append(members)
            ambiguous += len(labels) != len(members)
    siblings = [group for group in sibling_folders.values() if len({n for n, _ in group}) >= 2]
    sibling_ties = sum(len({n for n, _ in group}) != len(group) for group in siblings)
    summary = {
        "files": len(files),
        "bytes": sum(x.size for x in files),
        "distinct_names": len(names),
        "formats": dict(
            Counter(PurePosixPath(x.path).suffix.casefold() for x in files).most_common(12)
        ),
        "depth": depth,
        "branches": len(groups),
        "held_branches": len(held),
        "held_files": len(test),
        "train_files": len(files) - len(test) - ungrouped,
        "shallower": ungrouped,
        "branch_token_in_title": shared,
        "branch_tokens": len(branch_frequency),
        "ambiguous_branch_tokens": sum(n > 1 for n in branch_frequency.values()),
        "held_other_branch_only": other_only,
        "distinct_shared_tokens": len(token_counts),
        "marked_files": markers,
        "folder_and_name_marked": both,
        "folder_name_disagreement": conflicts,
        "sibling_families": len(siblings),
        "sibling_family_files": sum(map(len, siblings)),
        "sibling_ties": sibling_ties,
        "candidate_families": len(families),
        "family_files": sum(map(len, families)),
        "tied_families": ambiguous,
        "same_name_size_groups": len(same),
        "same_name_size_files": sum(map(len, same)),
        "support": cutoff,
        "directory_terms": directory_terms(files, depth, held),
        "training_terms": {w: counts[w] for w in sorted(vocab, key=lambda w: (-counts[w], w))},
        "context": dict(sorted(folder_terms.items(), key=lambda x: (-x[1], x[0]))[:24]),
    }
    return summary, test, known, same, families, siblings


def proposed(item: Item, vocab: set[str]) -> str | None:
    return next((w for w in reversed(endings(PurePosixPath(item.path).stem)) if w in vocab), None)


def anywhere(item: Item, vocab: set[str]) -> str | None:
    """Compare suffixes with matches before a date or annotation."""
    words = _WORD.findall(norm(PurePosixPath(item.path).stem))
    return max(
        (w for w in vocab if any((w == word if w.isascii() else w in word) for word in words)),
        key=lambda w: (len(w), w),
        default=None,
    )


def heldout(test: list[Item], known: set[str], vocab: set[str]):
    hits, new_hits, unseen = Counter(), 0, 0
    for item in test:
        label = proposed(item, vocab)
        if label:
            hits[label] += 1
        if norm(PurePosixPath(item.path).name) not in known:
            unseen += 1
            new_hits += bool(label)
    return dict(
        with_hint=sum(hits.values()),
        unseen=unseen,
        unseen_with_hint=new_hits,
        hints=dict(hits.most_common()),
    )


def reviewed_types(summary, review):
    words = list(summary["training_terms"])[:60]
    labels = review["types"]
    if (
        review["words"] != words
        or not isinstance(labels, list)
        or not labels
        or not all(isinstance(w, str) and w in words for w in labels)
        or len(set(labels)) != len(labels)
        or set(labels).intersection(review.get("states", []))
    ):
        raise ValueError("Review must refer to the current ranked training terms only")
    excluded = review.get("rejected_fragments", [])
    if not isinstance(excluded, list) or not all(w in labels for w in excluded):
        raise ValueError("Exclude only a reviewed term")
    approved = set(labels).difference(excluded)
    if not approved:
        raise ValueError("No terms left after review")
    return approved


def samples(test, known, vocab, depth):
    """Balances, not prevalence estimates. No identical training basename or repeated test basename."""
    strata = defaultdict(list)
    rng = random.Random(37)
    for item in test:
        p = PurePosixPath(item.path)
        if (
            p.suffix.casefold() not in SUPPORTED_SUFFIXES
            or not valid_path(item.path)
            or norm(p.name) in known
            or not 0 < item.size <= MAX_FILE_BYTES
            or p.name.startswith("~$")
        ):
            continue
        size_class = 0 if item.size <= 256 * 1024 else (1 if item.size <= 2 * 1024**2 else 2)
        strata[p.suffix.casefold(), size_class, bool(proposed(item, vocab))].append(item)
    taken = set()
    for key, items in sorted(strata.items()):
        rng.shuffle(items)
        per_branch = Counter()
        quota = 10 if key[2] else 6
        for item in items:
            name = norm(PurePosixPath(item.path).name)
            b = branch(item, depth)
            if name in taken or per_branch[b] >= 2:
                continue
            taken.add(name)
            per_branch[b] += 1
            yield item, key
            quota -= 1
            if quota == 0:
                break


_ANCHOR = re.compile(r"^\[(Page|Paragraph|Table) (\d+)\]\n", re.M)


def front_words(text, vocab):
    """Local, position-limited occurrence evidence. Do not export source lines."""
    result = {}
    parts = _ANCHOR.split(text)
    for kind, number, value in zip(parts[1::3], parts[2::3], parts[3::3], strict=True):
        if int(number) > (2 if kind == "Page" else 12):
            continue
        for line in value[:1500].splitlines():
            clean = re.sub(r"\s+", "", norm(line))
            for word in vocab:
                if word.isascii():
                    seen = re.search(
                        r"(?<![a-z0-9])" + re.escape(word) + r"(?![a-z0-9])", norm(line)
                    )
                else:
                    seen = word in clean
                if seen:
                    result.setdefault(word, (kind, int(number)))
    return result


async def inspect_sample(inv, item, vocab):
    from library.document_revisions.encrypted_input import EncryptedDocument, reject_encrypted_input

    try:
        original = inv.read(item, MAX_FILE_BYTES)
        fmt = PurePosixPath(item.path).suffix.lower()[1:]
        # PDF uses the queue's page cap and skip status. Word needs preview anchors.
        if fmt == "docx":
            reject_encrypted_input(original, fmt)
        text = await extract(item.path, original, source_sync=fmt == "pdf")
        inv.check_item(item)
        if not text:
            return "no_text", {}
        return "readable", front_words(text, vocab)
    except EncryptedDocument:
        return "encrypted", {}
    except ExtractError as exc:
        return exc.code, {}
    except (OSError, SourceUnavailable):
        return "changed_or_unavailable", {}


def compare(pairs):
    """Evaluate the same word against other readable documents of the same format."""
    by_type = Counter()
    matches = Counter()
    control = total = unknown_hits = 0
    for fmt, label, found in pairs:
        if not label:
            unknown_hits += bool(found)
            continue
        by_type[label] += 1
        matches[label] += label in found
        for other_fmt, other_label, other_found in pairs:
            if other_fmt == fmt and other_label and other_label != label:
                control += label in other_found
                total += 1
    return dict(
        readable_with_hint=by_type.total(),
        matched=matches.total(),
        readable_without_hint=len(pairs) - by_type.total(),
        body_only=unknown_hits,
        control_matches=control,
        control_pairs=total,
        per_term={w: [matches[w], n] for w, n in by_type.most_common()},
    )


async def evaluate(inv, test, known, vocab, depth):
    statuses = defaultdict(Counter)
    records, pairs, branches = [], [], set()
    for i, (item, (fmt, size, _)) in enumerate(samples(test, known, vocab, depth), 1):
        label = proposed(item, vocab)
        codes = tokens(branch(item, depth).rsplit("/", 1)[-1])
        state, found = await inspect_sample(inv, item, vocab | codes)
        front_codes = codes.intersection(found)
        title_codes = tokens(PurePosixPath(item.path).stem) & codes
        found = {w: loc for w, loc in found.items() if w in vocab}
        branches.add(branch(item, depth))
        statuses[fmt][state] += 1
        if state == "readable":
            pairs.append((fmt, label, found))
        records.append(
            dict(
                sample=i,
                format=fmt,
                size_bin=size,
                state=state,
                hint=label,
                anywhere=anywhere(item, vocab),
                terms=sorted(found),
                branch_token_in_front=bool(front_codes),
                branch_token_in_filename=bool(title_codes),
                same_token=bool(front_codes & title_codes),
                occurrence=found.get(label),
                other_term_count=len(found.keys() - {label}),
            )
        )
    return dict(
        status=dict(statuses),
        selected=len(records),
        branches=len(branches),
        **compare(pairs),
        records=records,
    )


def untied(groups):
    return [
        [x for _, x in sorted(members, key=lambda p: p[0])]
        for members in groups
        if len({v for v, _ in members}) == len(members)
    ]


def check_pairs(inv, groups):
    """Compare bytes, not mtime or directory proximity. Do not deduplicate or merge."""
    stats = Counter()
    candidates = [
        group
        for group in groups
        if all(
            valid_path(x.path)
            and PurePosixPath(x.path).suffix.casefold() in SUPPORTED_SUFFIXES
            and 0 < x.size <= MAX_FILE_BYTES
            for x in group
        )
    ]
    random.Random(71).shuffle(candidates)
    for group in candidates[:24]:
        a, b = group[0], group[-1]
        try:
            identical = inv.read(a, MAX_FILE_BYTES) == inv.read(b, MAX_FILE_BYTES)
            inv.check_item(a)
            inv.check_item(b)
        except (SourceUnavailable, OSError):
            stats["unavailable"] += 1
        else:
            stats["identical" if identical else "different"] += 1
    return dict(eligible=len(candidates), **stats)


def run(inv: Inventory, review=None, verify=False):
    generation, observed, directories, files = load_inventory(inv)
    summary, test, known, same, families, siblings = discover(files)
    summary.update(observed=observed, directories=directories)
    summary["raw_suffixes"] = heldout(test, known, set(summary["training_terms"]))
    if review is not None:
        vocab = reviewed_types(summary, review)
        summary["reviewed"] = heldout(test, known, vocab)
        summary["anywhere"] = sum(anywhere(item, vocab) is not None for item in test)
        summary["types"] = sorted(vocab)
        if verify:
            summary["sample"] = asyncio.run(evaluate(inv, test, known, vocab, summary["depth"]))
            summary["same_name_size_check"] = check_pairs(inv, same)
            summary["version_pair_check"] = check_pairs(inv, untied(families))
            summary["sibling_pair_check"] = check_pairs(inv, untied(siblings))
    elif verify:
        raise ValueError("Verification requires reviewed terms")
    inv.require_current(generation)
    return summary


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--source", required=True, type=Path)
    parser.add_argument("--state", required=True, type=Path)
    parser.add_argument("--refresh", action="store_true")
    parser.add_argument("--review", type=Path)
    parser.add_argument("--verify", action="store_true")
    args = parser.parse_args()
    if args.verify and not args.review:
        parser.error("--verify requires --review")
    review = json.loads(args.review.read_text(encoding="utf8")) if args.review else None
    inventory = Inventory(args.source, args.state)
    if args.refresh:
        inventory.refresh()
    print(json.dumps(run(inventory, review, args.verify), ensure_ascii=False, indent=2))


if __name__ == "__main__":
    main()
