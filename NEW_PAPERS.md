# New Papers Awaiting Review

Candidates that the [daily update](.github/workflows/daily-update.yml) found but did not add to the list by itself. The note under each one says why. Usually the language model was unsure about it, or its title is close to that of another paper. When no language model is available, every candidate waits here.

- **To accept a paper,** move its entry line (the one starting with `- [`) into the suggested section of [README.md](README.md) and delete the note under it. Any place in the section will do, because the next daily update sorts the list and corrects the counts. To do that at once, run `python scripts/update_stats.py`.
- **To accept the published version of a listed preprint,** put its entry line in place of the preprint's line, and delete the note.
- **To reject a paper,** delete the entry and its note.

Either way the paper will not come back, because every paper the bot has looked at is logged in [scripts/processed_ids.txt](scripts/processed_ids.txt).

### Control and Navigation

- [Smart Nanorobots for Selective Cancer Elimination: The Next Generation of Therapeutic Precision: A conceptual study](https://doi.org/10.63713/nib527) - International Journal of Science and Innovation 2026.12.
  - Found 2026-12-29 in OpenAlex. Suggested: Control and Navigation. Why: No abstract; unclear magnetic actuation and learning component. (openai/gpt-oss-120b via api.groq.com)

### Related: Learning for Other Microswimmers and Active Matter

- [Autonomous Control of Biochemical Nanorobots for Retinal Navigation](https://doi.org/10.1007/978-3-032-28520-1_82) - DiGiCES 2025.
  - Queued again on 2026-12-29. Suggested: Related: Learning for Other Microswimmers and Active Matter › Chemical and biohybrid micromotors. Why: it was rejected without an abstract, and its index keywords mention neural network control (manual review)
