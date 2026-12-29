# What can a catalogue tell us before parsing?

Use this local experiment to find recurring terms, ambiguous identifiers and possible version families on a mounted, approved directory. It works on the owner's separate Inventory, not the running broker's private index. Keep the state and reports private: even a term or a file extension can identify a source.

## Run on one source

From the repository root, activate the Library environment. Set SOURCE to the absolute path of the approved directory and STATE to an absolute, private, local directory outside the source. Do not reuse a worker's state.

1. Enumerate metadata and inspect the JSON on stdout:

   ```sh
   python -m tools.catalogue_discovery --source "$SOURCE" --state "$STATE" --refresh
   ```

2. Review the first 60 keys of `training_terms` (or all if fewer). Create a private JSON review file with `words` set to that ordered list, `types` to a nonempty subset of plausible document kinds, and optional `states` and `rejected_fragments` arrays. Use separate lists for folder context and title terms. The program makes no network or inference calls beyond reading the mounted source. A review can be prepared manually. For example, if only two terms qualified:

   ```json
   {"words":["minutes","updated"],"types":["minutes"],"states":["updated"]}
   ```

3. Compare the reviewed vocabulary to the held-out branches with the same snapshot:

   ```sh
   python -m tools.catalogue_discovery --source "$SOURCE" --state "$STATE" --review "$REVIEW"
   ```

4. Add `--verify` only when approved to read sampled originals as the current OS user. It opens up to 96 individual PDF/DOCX samples and up to 24 pairs each for duplicate names/sizes, same-folder versions and sibling-folder versions. Originals pass through memory only. The report contains terms and position hints, not quoted paragraphs or original files.

## Interpret the observations

- P28 adds `directory_terms` for normalized immediate parent names present in at least five training branches. Each distinct parent counts once. The `held_titles` count measures occurrences in held-out filenames. Owner review determines which labels qualify for navigation. See [P28](SEARCH_PHASE_28.zh-CN.md).

- The split uses the largest relative increase in branches with at least ten files, requiring five supported branches and 90% depth coverage. It holds out every fifth branch after a fixed shuffle. A shallow or flat collection may not support this evaluation. A branch is not a known project or a permission boundary.
- The vocabulary uses only training filenames. It counts suffixes of the last Chinese word run or the final Latin word, requiring support in five branches and at least 0.1% of training files (minimum ten). Name matching uses NFKC and case folding. The identifier check considers shared letter/digit tokens, not a fixed prefix. Copies can cross branches; the body sample excludes training basenames.
- `raw_suffixes` measures repeated strings, including fragments and workflow notes. `reviewed` measures reviewed suffix matches. `anywhere` searches the entire filename stem for those terms. All three are coverage, not classification accuracy.
- Sampling is stratified by format, size (up to 256 KiB, 2 MiB and 16 MiB) and presence of a suffix hint. Encrypted files and PDFs above 200 pages are skipped. The local extractor uses no OCR. Absence of native text is not a blank-page diagnosis.
- Verification checks the first 1,500 characters per native block in PDF pages 1–2 or the first 12 top-level Word blocks. `occurrence` is a parser position hint, not an authoritative citation. The control reuses a word against every other readable document of the same format with a different nonempty label. Those comparisons are correlated. Neither word overlap nor the control estimates precision.
- A version family requires distinct explicit markers and a common normalized stem, format and folder. For sibling folders named solely by version, the folder and file numbers must agree and the outer folder must match. Conflicts and tied markers do not participate in byte comparisons. Compare endpoints only. Different bytes need not represent a business change, and identical bytes can have different access rights and uses.

Run the synthetic checks with `python -m pytest tests/test_catalogue_discovery.py tests/test_source_catalog.py`. A second authorized collection and independent labels are needed before claiming cross-department accuracy.
