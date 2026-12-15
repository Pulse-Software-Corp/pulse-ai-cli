# Working with Pulse CLI v2

## Credentials

`pulse login` uses browser approval and PKCE. `pulse login --device` works on remote hosts. Both mint a key for this device. `pulse login --no-web` prompts privately for an existing key. `pulse whoami --json` checks the active key against v2 usage and shows its source and expiry.

A key acts as the person who created it, with that person's role, and `pulse login` signs you in as yourself. A key created in the dashboard can be [limited to some permissions](https://docs.runpulse.com/v2/authentication#limit-a-key): `jobs:run` covers parse, extract, split, tables, charts, classify, batch and pipeline, `evals:write` covers the eval commands, and `configs:write`, `webhooks:write`, `usage:read` and `org:read` cover theirs. A command the key has no permission for ends with `PERMISSION_DENIED` and names the permission. `pulse whoami` accepts a key that can't read usage.

The CLI checks `--api-key`, `PULSE_API_KEY`, the OS keychain, then `~/.pulse/config.toml` in that order. If the keychain refuses a stored key, a command that needs it stops with an error instead of using the file. The file fallback is plaintext with mode 0600. Use `PULSE_CONFIG_DIR` to isolate profiles. `pulse logout` forgets a stored key and revokes a device key it minted. It leaves environment variables alone.

Use `--base-url` or `PULSE_API_URL` for a custom v2 host, and `PULSE_PLATFORM_URL` for browser login and platform links. Only use a host you trust with your key.

## Process one document or many

```sh
pulse parse report.pdf --pages 1-5 --html --footnotes -o report.md
pulse parse ./invoices --document-metadata -o ./results
pulse batch ./invoices --no-wait
pulse batch --folder-url s3://public-bucket/reports/ --no-wait
pulse batch result batch-ID --all
pulse classify invoice.pdf -c Invoice -c Receipt -c Other
pulse pipeline report.pdf --step '{"type":"parse","config":{"model":"ultra-2"}}' \
  --children '[{"type":"tables","config":{"format":["json"]}}]'
```

A directory expands recursively in sorted order, skipping hidden files and symlinks. `parse` starts separate jobs. `batch` submits up to 1,000 files or URLs as one batch and returns a paginated manifest of job states. A pipeline returns the status and ID of each step. Fetch individual payloads with `pulse jobs result ID`.

A completed parse can feed several commands. This example uses `jq` to reuse the ID.

```sh
pulse parse invoice.pdf -o parsed.json
id=$(jq -r .parse_id parsed.json)
pulse extract "$id" --schema invoice.json --format raw
pulse split "$id" -t 'Terms:Payment terms' -t 'Line items'
pulse tables "$id" --format html,json
pulse charts "$id" -e csv -e excel --download-exports ./exports
```

For an inline schema, try `--schema '{"type":"object","properties":{"total":{"type":"number"}}}'`. Supplying a file or URL instead of an ID starts a billable parse and waits for it before submitting the next job, even with `--no-wait`. The terminal then names the parse ID, so you can pass it to the next step. If the next step fails, the error gives the parse ID and the same command with it, so a retry does not parse again. If the parse outlasts the wait, the error says to run that command once `pulse jobs get` shows the parse completed. Use `--dry-run` to preview the sequence, with `parse-PREVIOUS` standing in for the new ID. Server permissions, URL accessibility, credits and product-specific rules still apply.

`--pages` on `extract`, `tables` or `charts` given a file limits that step, not the automatic parse, which reads and bills every page. To limit the parse too, run `pulse parse report.pdf --pages 1-5 --no-wait`, and once `pulse jobs get parse-ID` shows completed, pass the parse ID to the step.

### Organizations that delete a result once it is read

Waiting for a job, `--watch` and `result` each read the result, and the first read is the only one. On a terminal, pass `--json` or `-o FILE` whenever you read, or the summary is all you keep. A file passed straight to a step (`pulse extract FILE --schema …`, and `split`, `tables` and `charts`) works, because the automatic parse is not read. A parse that has been read cannot feed a later step: the step answers `RESULT_EXPIRED`. To reuse a parse, run the steps first and read the parse last: `pulse parse FILE --no-wait`, check `pulse jobs get parse-ID` until it shows completed, run the steps with the ID, then `pulse parse result parse-ID -o parse.json`. Or run the parse and its steps together with `pulse pipeline`.

## Jobs and automation

- `pulse parse run -h` shows the underlying route and flags. The shorter `pulse parse report.pdf` also works. Search by path, verb or operation ID with `pulse routes`.
- `--body`, `--config`, `--schema` and other object inputs accept literal JSON, a filename, `@file` or `-` for stdin. For lists of strings use comma-separated values, a JSON array or `@file`. A full request body can include local paths in `file` or `files`. Review it before use.
- Use `--config-id` in place of inline config. Uploads open only when the validated plan runs. Preview masks URL credentials, query strings and webhook secrets. Treat the rest of the preview as document data.
- The CLI submits asynchronous jobs by default, polls status, and fetches results on completion. `--sync` asks Pulse to answer once the job is done, and waits up to `--timeout` for that answer. `--no-wait` returns the submission receipt. Poll with `pulse jobs get parse-ID` or resume with `pulse jobs get parse-ID --watch`. `pulse open parse-ID` opens the job in the dashboard, and an eval, run or dataset ID opens your evals.
- Waits default to 900 seconds per job with a 2 second poll interval. Use `--timeout` and `--poll-interval` to adjust them. Ctrl+C during polling stops the wait and prints a resume command. With several inputs, it first prints the results already read. To stop the server job, run `pulse jobs cancel parse-ID`. A timeout does not replay the submission. A status check that finds Pulse busy or unreachable is tried again, after any `Retry-After`, up to five times in a row. Submissions are never retried.
- Piped output and `--json` preserve the response body. Output for multiple inputs is an array in input order. If one fails, the CLI names its file or URL, continues and exits nonzero. `-o report.json` saves the full result. For a completed parse, `-o report.md` saves Markdown. A directory receives files by ID, with both formats for parses. Existing files are never overwritten, and a folder the CLI creates is readable only by you. An output path that cannot be written is refused before anything is submitted. A result without an ID, such as a batch manifest, is saved as `result.json`, so a directory that already has one is refused before anything is submitted. Chart exports whose names are taken go in a folder named for the job's `charts_id`. If a finished job's result cannot be saved, the CLI prints it and exits nonzero, so a result that was read is never lost. Add `--json` to print a saved result too.
- Use `--all` on paginated lists, or `--limit` and `--cursor` for one page. Waiting for a batch collects its entire manifest.
- Run `pulse --no-animation` or set `PULSE_NO_ANIMATION=1` for a static shell. `NO_COLOR=1` disables color and motion. `pulse dashboard --once` prints a usage snapshot.

## Evaluate a configuration

Save a JSON array as `documents.json`. Each pair points to a document and its matching ground truth. Use links Pulse can open without signing in.

```json
[{"file_url":"https://example.org/invoice.pdf","ground_truth_url":"https://example.org/truth.json"}]
```

With `jq` installed, create a dataset, name the eval, and compare parse runs.

```sh
dataset=$(pulse evals parse dataset create --name Invoices --documents documents.json | jq -r .dataset_id)
ev=$(pulse evals parse create --dataset-id "$dataset" --name Accuracy | jq -r .eval_id)
pulse evals parse run "$ev" --name Baseline
pulse evals parse runs "$ev" --all
```

For an extract eval, use a document list with each document's ground truth and the JSON Schema you want to test.

```sh
dataset=$(pulse evals extract dataset create --name Totals --documents extract-documents.json \
  --parse-config '{"model":"ultra-2"}' --schema invoice.json | jq -r .dataset_id)
ev=$(pulse evals extract create --name Totals --dataset-id "$dataset" | jq -r .eval_id)
pulse evals extract run "$ev" --name Baseline --schema invoice.json --no-wait
pulse evals extract status RUN_ID --watch --json
```

Use the returned run ID and the matching eval type. `pulse evals list` and `pulse evals datasets list` accept `--type parse` or `--type extract`. Use `pulse evals parse cancel RUN_ID` to cancel a run. Dataset deletion and cancellation require confirmation. A run is billed for the parses and extractions it starts, and for any ground truth Pulse makes.

## Saved configs and account controls

```sh
pulse parse configs create --name Reports --model ultra-2 --html
pulse parse configs list
pulse parse configs get CONFIG_ID
pulse parse configs update CONFIG_ID --name Reports-v2 --if-match ETAG
pulse parse invoice.pdf --config-id CONFIG_ID
pulse webhook list
pulse webhook ping webhook-ID
pulse settings org get
pulse usage --from 2026-11-01T00:00:00Z --to 2026-12-01T00:00:00Z
```

Parse, extract, split, classify, tables, charts and pipeline each have `configs`. Use the exact `etag` from the last read with `--if-match` for updates and deletes. Config updates replace the whole supplied config. For destructive commands and secret rotation, scripts must pass `--yes`. Webhook creation and rotation return a signing secret once. Store it privately. An API key can't change organization settings. An admin changes them in the dashboard.

## Migration and development

Coming from 0.2.0:

| 0.2.0 | 2.x |
| --- | --- |
| `pulse extract report.pdf` wrote `report.pulse.md` and `report.pulse.json` | `pulse parse report.pdf` prints the Markdown. It writes files only with `-o`, named by job ID: `-o ./results` gives `parse-ID.md` and `parse-ID.json` |
| `extract --schema S` returned the Markdown and the fields | `extract --schema S` returns the fields, without the Markdown |
| `extract --pages` limited the parse | `parse --pages`. On `extract`, `tables` or `charts` given a file, `--pages` limits only that step |
| `--model default` or `pulse-ultra-2` | `--model ultra-2` |
| `--chunking semantic,header,page,recursive` | `--chunking semantic`, with `--chunk-size` |
| `schema apply EXTRACTION_ID --schema S` | `extract parse-ID --schema S`, with `--effort high` for the old `--effort` |
| `schema generate`, `schema apply --extraction-ids`, `--split-id` and `--split-schema-config`, `charts --split-id`, `tables --merge` and `--charts-to-tables` | Removed |
| `split --topics-file F` and `--split-config-id ID`, `tables -f` | `split --topics F` and `--config-id ID`, `tables --format` |
| `jobs get -w` | `jobs get --watch` |
| `jobs cancel` cancelled at once | It asks first. Scripts pass `--yes` |
| `usage --days N` | `usage --from TIME --to TIME` |
| v1 job and extraction IDs | Not accepted. Use v2 IDs such as `parse-…` |

This package needs `pulse-ai` 2.1.0 or a later 2.x in an isolated environment. The old `pulse-python-sdk` also owns the `pulse` import and must be kept separate.

The CLI ships with a snapshot of the public v2 API. Upgrade the package to pick up new commands. Every request goes through the installed SDK's method for its operation. A command the installed SDK has no method for asks you to upgrade `pulse-ai`. Responses keep fields the snapshot does not list. A request field it does not list is refused locally, with a note to upgrade the CLI.
