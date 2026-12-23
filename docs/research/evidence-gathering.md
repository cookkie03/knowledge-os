# Does searching in steps find more evidence?

Date: 2026-12-23. Issue #44, first step of ADR 22. Harness: [bench/evidence](../../bench/evidence/README.md).

**Result.** Splitting a question helps a little for passages and clearly for conflicting facts, and an agent can do it with the
tools it has. So the server's instructions now ask for it, and the tool `gather_evidence` is **not proposed**.

Ollama 0.40.25, `qwen3-embedding:0.6b`, 152 chunks, 24 questions with 50 answerable parts and 8 without an answer.

| Strategy | parts found | questions complete | searches | chunks | characters |
|---|---|---|---|---|---|
| one search (8 hits) | 48 of 50 | 22 of 24 | 1.0 | 8.0 | 2,284 |
| one longer search | 50 of 50 | 24 of 24 | 1.0 | 19.3 | 5,670 |
| one search per part, same total | 48 of 50 | 23 of 24 | 2.4 | 6.6 | 1,793 |
| one search per part | 50 of 50 | 24 of 24 | 2.4 | 15.2 | 3,944 |
| two searches per part (meaning, words) | 50 of 50 | 24 of 24 | 4.8 | 26.9 | 8,706 |

Italian and English differ by one or two parts at most.

- **Passages.** One search already finds 96%. One search per part finds the rest with 30% less text than one longer search.
  A second search by words, which `gather_evidence` would have added, finds nothing more and doubles the text.
- **Conflicts.** Both sides of 6 conflicting facts were shown 2 times when asking the whole question and 6 times when
  asking about the part.
- **Missing answers.** The best score is 0.48 to 0.74 when an answer exists and 0.41 to 0.53 when it does not (5% to 95%).
  A threshold that silences every empty part (0.55) also loses 36% of the good ones. A tool could not say "not found"
  from the score: the agent has to read the passage.

**Limits.** The corpus is small, so one search is close to the maximum and the gain on a real index may differ. The parts were
split by hand. Whether agents follow the instructions, and whether their written answers and refusals are right, was not
measured: that needs runs with a model. `gather_evidence` is worth asking for again if such runs show that agents do not
split questions.
