- The retrieval evaluation has a larger, harder measurement set: `tools/eval_retrieval.py --set
  large` asks 144 questions, at least 20 per question kind, about 316 generated look-alike
  documents in six file types, Dutch and English (#470). The small set stays the fast default;
  `docs/operations/evaluation.md` describes how to generate, index and run the large set.
