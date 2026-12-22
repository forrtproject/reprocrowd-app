# Benchmarks

What we have measured about ReproCrowd's workflow, such as how well a recipe or model extracts targets, and how to run each measurement again. Each benchmark is a write-up with its goal, setup and results, plus the one script that produced them. Setups are posted as soon as they have run properly from start to finish, so `preliminary` results are here for feedback, not to be relied on.

**Check the supervision label before you use a number.** `Human supervised` means that a person did or checked the reference data, the adjudication and the final write-up. Everything else is `Fully autonomous`. The [guide](AGENTS.md#supervision-label) has the exact definitions.

To add a benchmark, read the [guide](AGENTS.md) and copy the [template](TEMPLATE.md). The packages behind the results are in [forrtproject/reprocrowd-pilots](https://github.com/forrtproject/reprocrowd-pilots).

## List the benchmarks

Each benchmark's files start with its date. From the repository root, this lists every one with its supervision label and status:

```sh
git grep -E "^- (Supervision|Status):" -- "benchmarks/20*.md"
```

No output means that there are none yet.

## Not here

- The external model index behind the app's model recommendations: [`docs/model-benchmark.md`](../docs/model-benchmark.md).
- The independent benchmark in [forrtproject/reprocrowd](https://github.com/forrtproject/reprocrowd), with its own reference data and scoring.
