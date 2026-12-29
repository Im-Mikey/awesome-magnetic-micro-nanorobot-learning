# New Papers Awaiting Review

Candidates that the [daily update](.github/workflows/daily-update.yml) found but did not add to the list by itself. When a language model judges the papers, only the ones it is unsure about wait here. With keyword rules alone, every candidate waits here.

- **To accept a paper,** move its entry line (the one starting with `- [`) into the suggested section of [README.md](README.md), leave the indented "Found …" note behind, then run `python scripts/update_stats.py`.
- **To reject a paper,** delete it.

Either way the paper will not come back, because every paper the bot has looked at is logged in [scripts/processed_ids.txt](scripts/processed_ids.txt).

### Control and Navigation

- [Smart Nanorobots for Selective Cancer Elimination: The Next Generation of Therapeutic Precision: A conceptual study](https://doi.org/10.63713/nib527) - International Journal of Science and Innovation 2026.12.
  - Found 2026-12-29 in OpenAlex. Suggested: Control and Navigation. Why: No abstract; unclear magnetic actuation and learning component. (openai/gpt-oss-120b via api.groq.com)

### Related: Learning for Other Microswimmers and Active Matter

- [Hydrogel-Based Nano/Micromotors as Intelligent Actuators and Sensor Platforms](https://doi.org/10.1016/j.trac.2026.119371) - TrAC Trends in Analytical Chemistry 2026.12.
  - Found 2026-12-24 in OpenAlex. Suggested: Related: Learning for Other Microswimmers and Active Matter › Chemical and biohybrid micromotors. Why: No abstract; unclear actuation and learning component. (openai/gpt-oss-120b via api.groq.com)
