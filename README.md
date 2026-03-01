# MassHealth Form OCR Extractor

`extract_masshealth_fields.py` extracts data from MassHealth PDF forms using either:
- `local_ocr` (Poppler + Tesseract)
- `ollama_deepseek` (DeepSeek OCR via local Ollama, with per-page fallback to Tesseract on timeout)

It supports both:
- Filled forms (returns `filled_entries`, `checked_options`, and legacy `people` fields when applicable)
- Blank templates (returns full `form_items` structure with questions, labels, and options)

## Files in this folder

- Script: `/Users/blee/dev/bin/OCR-tests/extract_masshealth_fields.py`
- Real form sample: `/Users/blee/dev/bin/OCR-tests/ACA-3-0325.pdf`
- Local full output: `/Users/blee/dev/bin/OCR-tests/aca_full_local.json`
- DeepSeek full output: `/Users/blee/dev/bin/OCR-tests/aca_full_deepseek.json`

## Requirements

Local OCR:
- `pdftotext`, `pdftoppm` (Poppler)
- `tesseract`
- Python 3

DeepSeek OCR:
- `ollama` running locally
- Model installed: `deepseek-ocr:latest`

Check tools:

```bash
command -v pdftotext
command -v pdftoppm
command -v tesseract
command -v ollama
ollama list | rg deepseek-ocr
```

## Quick Start

Run local OCR on full file:

```bash
python3 /Users/blee/dev/bin/OCR-tests/extract_masshealth_fields.py \
  /Users/blee/dev/bin/OCR-tests/ACA-3-0325.pdf \
  --engine local_ocr \
  --force-ocr \
  --progress \
  --output /Users/blee/dev/bin/OCR-tests/aca_full_local.json
```

Run DeepSeek OCR on full file (no max-page limit, completes full file):

```bash
python3 /Users/blee/dev/bin/OCR-tests/extract_masshealth_fields.py \
  /Users/blee/dev/bin/OCR-tests/ACA-3-0325.pdf \
  --engine ollama_deepseek \
  --progress \
  --ollama-timeout-s 15 \
  --deepseek-timeout-retries 0 \
  --deepseek-max-timeouts 0 \
  --output /Users/blee/dev/bin/OCR-tests/aca_full_deepseek.json
```

## Important Runtime Behavior

DeepSeek mode now:
- Prints page-by-page progress to stderr with `--progress`
- Retries timed-out pages (`--deepseek-timeout-retries`)
- Falls back to local Tesseract per page on timeout (default enabled)
- Does **not** stop early when `--deepseek-max-timeouts 0` (default)

Example timeout warnings in output JSON:

```json
[
  "timeout: model 'deepseek-ocr:latest' exceeded 15s on page-06.png (attempt 1/1)",
  "fallback_local_ocr: used tesseract for page-06.png"
]
```

## Output Schema

Top-level keys:
- `form_variant`
- `engine`
- `extraction_method`
- `page_count_processed`
- `form_items`
- `filled_entries`
- `checked_options`
- `normalized_fields`
- `people` (legacy form parsing)
- `warnings` (only when present)

Minimal example:

```json
{
  "form_variant": "ACA-3-0325",
  "engine": "local_ocr",
  "extraction_method": "local_ocr",
  "page_count_processed": 38,
  "form_items": [
    {
      "page": 3,
      "section": "STEP 1) Person 1. Tell us about yourself. Please print clearly.",
      "question_id": "1",
      "question_text": "First name, middle name, last name, and suffix",
      "answer_type": "text",
      "options": []
    }
  ],
  "filled_entries": [],
  "checked_options": [],
  "normalized_fields": {},
  "people": []
}
```

## Getting Specific Items

Count detected form items:

```bash
jq '.form_items | length' /Users/blee/dev/bin/OCR-tests/aca_full_local.json
```

Show core fields (name/address/phone/email/ssn):

```bash
jq '.form_items[]
| select(.question_text|test("first name|street address|mailing address|phone number|email address|social security|ssn|date of birth";"i"))
| {page, section, question_id, question_text, answer_type, options}' \
/Users/blee/dev/bin/OCR-tests/aca_full_local.json
```

Show all questions with options:

```bash
jq '.form_items[]
| select((.options|length)>0)
| {page, question_id, question_text, options}' \
/Users/blee/dev/bin/OCR-tests/aca_full_local.json
```

Show only filled values (for filled PDFs):

```bash
jq '.filled_entries' /Users/blee/dev/bin/OCR-tests/aca_full_local.json
```

## Useful CLI Options

Core:
- `--engine {local_ocr,ollama_deepseek}`
- `--output <file>`
- `--progress`
- `--include-ocr-text`

Page selection:
- `--page-from <n>`
- `--page-to <n>`
- `--max-pages <n>`

Local OCR:
- `--force-ocr` (skip text layer, use image OCR directly)

DeepSeek:
- `--ollama-model deepseek-ocr:latest`
- `--ollama-timeout-s <seconds>`
- `--deepseek-timeout-retries <n>`
- `--deepseek-timeout-backoff <multiplier>`
- `--deepseek-max-timeouts <n>` (`0` = never stop early)
- `--no-deepseek-fallback-local-ocr`

Benchmark:
- `--benchmark`
- `--runs <n>`
- `--expected-json <file>`

## Troubleshooting

DeepSeek appears to hang:
- Use `--progress` to see per-page activity.
- Reduce timeout and allow fallback:
  - `--ollama-timeout-s 15`
  - `--deepseek-timeout-retries 0`
  - `--deepseek-max-timeouts 0`

Local output has no filled values:
- Confirm if PDF is actually blank template.
- Check `form_items` instead of `filled_entries` for blank forms.

No OCR tools found:
- Install Poppler and Tesseract, then rerun.
