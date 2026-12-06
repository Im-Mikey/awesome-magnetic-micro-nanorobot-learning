# New Papers Awaiting Review

Candidates that the [daily update](.github/workflows/daily-update.yml) found but did not add to the list by itself. When a language model judges the papers, only the ones it is unsure about wait here. With keyword rules alone, every candidate waits here.

- **To accept a paper,** move its entry line (the one starting with `- [`) into the suggested section of [README.md](README.md), leave the indented "Found …" note behind, then run `python scripts/update_stats.py`.
- **To reject a paper,** delete it.

Either way the paper will not come back, because every paper the bot has looked at is logged in [scripts/processed_ids.txt](scripts/processed_ids.txt).

### Manipulation and Cargo Delivery

- [Thin-layered multi-material compliant parallel smart microsystem with low-voltage electromagnetic actuation for precision 3D manipulation](https://doi.org/10.1016/j.surfcoat.2026.134226) - Surface and Coatings Technology 2026.12.
  - Found 2026-12-06 in OpenAlex. Suggested: Manipulation and Cargo Delivery. Why: Title lacks learning component; abstract missing, unclear if ML used (openai/gpt-oss-120b via api.groq.com)
