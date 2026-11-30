# Stage journal articles for Library

From a repository checkout, run the collector with a fresh output directory:

```sh
python -m tools.journal_collector --output <staging-directory>
```

The default run queries Crossref and optionally OpenAlex. It stages metadata
cards, candidate full text, `manifest.jsonl`, `errors.jsonl`, and `summary.json`.
It does not contact a Library server. Add `--from-date` and `--until-date` to
set the inclusive date range, or `--no-oa-resolver` to skip OpenAlex.

Review the manifest and licence information before using staged content.
Use `--upload` with a trusted Library `--base-url` to explicitly authorize
uploads for that run. This option collects again, then uploads under
`/journals/<journal>/<year>/`; existing files are skipped. If authentication is
required, set `LIBRARY_API_TOKEN` in the environment rather than passing it
on the command line. The uploader does not follow redirects and rejects
file paths outside the staging subdirectories. It does not start workers or
delete existing Library entries.
