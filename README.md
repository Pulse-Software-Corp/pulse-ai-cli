# Pulse CLI

Parse a document, extract fields and compare eval runs from the terminal. Requires Python 3.11 or newer.

```sh
uv tool install "pulse-ai-cli>=2,<3"
pulse login
pulse parse invoice.pdf --dry-run
pulse routes --json
```

A dry run shows the request without uploading the file. Remove `--dry-run` to submit a billable job. For scripts, set `PULSE_API_KEY` in your environment and use `--json`.

```sh
pulse evals list --json
pulse evals parse run EVAL_ID --name baseline --dry-run
pulse evals extract result RUN_ID --json
```

Run `pulse` for the command browser or `pulse COMMAND --help` for flags. Use `NO_COLOR=1` for plain text.

If your organization deletes a result once it is read, pass `--json` or `-o FILE` whenever you read one: the first read is the only one.

[Usage guide](https://github.com/Pulse-Software-Corp/pulse-ai-cli/blob/main/GUIDE.md) · [API documentation](https://docs.runpulse.com/v2/introduction)
