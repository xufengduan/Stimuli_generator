---
name: stimmas
description: Design or generate experimental stimulus items for a research study with specified conditions, checks and ratings, or follow up on an existing StimMAS run. Exclude general writing, CSV editing, model evaluation and plugin development.
---

# StimMAS

For a new stimulus-generation request, ask this question first and wait for the answer: “Would you like to review and edit the study in the web form before generation, or run it fully automatically?” If they already chose one of these modes in their request, honor it directly. A request for design alone ends at the preview. Use the existing batch ID for status, results or cancellation.

## Draft the study with Auto-generate properties

For every new study, first write the experimental design with its research question, item components, conditions, mandatory constraints and matching controls. Preserve the researcher's examples verbatim in `examples`. When none were supplied, draft complete examples in the requested stimulus language and label them “proposed examples” in the user-facing preview. An item includes all its conditions in the same row. Keep the examples separate from the target number of new items.

Call `get_design_prompt(design, examples)` and follow its returned web Auto-generate properties instructions. Use the current study's examples in the proposal. Derive a separate yes/no requirement for each independently testable constraint, and choose scoring dimensions that reflect the design. Describe what high and low scores mean and retain any scale requested by the researcher. Use the worked example to learn the format; derive the content from the current experiment.

In the `preview_study(study=...)` call, use these exact section keys:

- `Experimental Design`: the design text.
- `Stimuli Examples`: complete example objects with values for every component.
- `Components`: ordered field names, including each experimental condition.
- `Requirements`: named, independently assessable yes/no checks.
- `Scoring Dimensions`: named scales, each with `description`, integer `minimum` and `maximum`.

Include `version: 1` and positive integer `items`. Use `unique_elements` for named fields requiring cross-item uniqueness. The tool returns the normalized runtime `study` and a `formatted_preview` for the researcher. Show the preview with the actual example texts. In frontend mode, open the returned study in the editable form. In automatic mode, carry it into generation without pausing for approval and include the preview with the results. Choose `codex` in Codex unless the researcher selects another available assistant.

### Web form prompt and worked example

Read the [original Auto-generate properties prompt](references/auto-generate-properties.txt) for the complete worked example and response format. The following calls use the same design, stimuli, requirements and scale descriptions. The preview adds the required API metadata and uses the web form’s default item count.

Arguments to `get_design_prompt`:

```json
{
  "design": "This experiment investigates whether individuals tend to prefer shorter words in predictive linguistic contexts.\nEach stimulus item consists of a word pair and two sentence contexts:\n- The two words differ in length, with the shorter being an abbreviation of the longer. They are semantically equivalent and commonly used interchangeably in everyday English (e.g., chimp/chimpanzee, math/mathematics, TV/television).\n- Word pairs that form common multi-word expressions (e.g., final exam) are excluded.\n- The target word is omitted at the end of both sentence contexts:\n- One is a neutral context, which does not predict the target word.\n- The other is a supportive context, which strongly predicts the target word.\n- Both contexts are matched in length and plausibility.",
  "examples": [
    {
      "word_pair": "math / mathematics",
      "neutral_context": "Susan introduced herself as someone who loved…",
      "supportive_context": "Susan was very bad at algebra, so she hated…"
    },
    {
      "word_pair": "bike / bicycle",
      "neutral_context": "Last week John finally bought himself a…",
      "supportive_context": "For commuting to work, John got a new…"
    }
  ]
}
```

Arguments to `preview_study`:

```json
{
  "study": {
    "version": 1,
    "items": 10,
    "Experimental Design": "This experiment investigates whether individuals tend to prefer shorter words in predictive linguistic contexts.\nEach stimulus item consists of a word pair and two sentence contexts:\n- The two words differ in length, with the shorter being an abbreviation of the longer. They are semantically equivalent and commonly used interchangeably in everyday English (e.g., chimp/chimpanzee, math/mathematics, TV/television).\n- Word pairs that form common multi-word expressions (e.g., final exam) are excluded.\n- The target word is omitted at the end of both sentence contexts:\n- One is a neutral context, which does not predict the target word.\n- The other is a supportive context, which strongly predicts the target word.\n- Both contexts are matched in length and plausibility.",
    "Stimuli Examples": [
      {
        "word_pair": "math / mathematics",
        "neutral_context": "Susan introduced herself as someone who loved…",
        "supportive_context": "Susan was very bad at algebra, so she hated…"
      },
      {
        "word_pair": "bike / bicycle",
        "neutral_context": "Last week John finally bought himself a…",
        "supportive_context": "For commuting to work, John got a new…"
      }
    ],
    "Components": [
      "word_pair",
      "neutral_context",
      "supportive_context"
    ],
    "Requirements": {
      "Synonymy": "Do the two words convey the same meaning?",
      "Abbreviation": "Is the shorter word an abbreviation of the longer word?",
      "Shared morpheme": "Do both words share a common morpheme?",
      "Not Phrase": "Is neither word part of a multi-word phrase?",
      "Real Word": "Are both words attested and used in natural English?",
      "Short-Long Order": "Is the shorter word listed first in the pair?",
      "Neutral Context Unpredictive": "Is the neutral context truly non-predictive of the target word?",
      "Supportive Context Predictive": "Does the supportive context reliably elicit the target word?"
    },
    "Scoring Dimensions": {
      "unpredictability_neutral": {
        "description": "Degree to which the neutral context fails to predict the target (higher = more unpredictable; from 0 to 10)",
        "minimum": 0,
        "maximum": 10
      },
      "predictability_supportive": {
        "description": "Degree to which the supportive context cues the target (higher = more predictable; from 0 to 10)",
        "minimum": 0,
        "maximum": 10
      },
      "word_pair_frequency": {
        "description": "Frequency with which the two words are used interchangeably(higher = more frequent; from 0 to 10)",
        "minimum": 0,
        "maximum": 10
      },
      "word_frequency_short": {
        "description": "Corpus frequency of the short word(higher = more frequent; from 0 to 10)",
        "minimum": 0,
        "maximum": 10
      },
      "word_frequency_long": {
        "description": "Corpus frequency of the long word(higher = more frequent; from 0 to 10)",
        "minimum": 0,
        "maximum": 10
      },
      "neutral_context_plausibility": {
        "description": "Realism and coherence of the neutral context(higher = more plausible; from 0 to 10)",
        "minimum": 0,
        "maximum": 10
      },
      "supportive_context_plausibility": {
        "description": "Realism and coherence of the supportive context(higher = more plausible; from 0 to 10)",
        "minimum": 0,
        "maximum": 10
      }
    }
  }
}
```

Pass the returned study to the tool for the selected mode.

Each agent processes up to `batch_size` complete items per model request (default 10). The study item count sets the total. Each item includes all its conditions. Only accepted items advance to scoring. A pilot `limit` reduces the total.

## Frontend review

When the researcher chooses frontend review, call `open_review` with the current study, selected assistant and batch size. Open the returned `review_url` visibly and provide the link. The form contains the actual study. The researcher can edit it and start it once with **Generate stimulus**. Leave generation to the form in this workflow. For an explicitly requested chat-only preview, use `preview_study`; after approval use `start_batch` with the approved study, `run_mode="reviewed"` and its `preview_id`.

## Auto research

Use this when the user explicitly asks for autonomous research or delegates stimulus design and generation without intermediate review. Fill routine gaps, record the assumptions in the study, and call `preview_study` to check the configuration. Start with `run_mode="auto_research"`. Continue checking `batch_status` until the run has finished or failed. Reuse the batch ID after a delayed status query. Keep the user's required conditions, criteria and item count across the run. If StimMAS returns a partial batch or missing ratings, report the exact counts and reason. Preserve the original constraints when addressing a recoverable failure. Ask only when essential study information or platform authorization prevents further progress.

In both modes, report how many items were requested, completed, validated and fully scored. Return the study, materials CSV and detailed CSV links. Use `cancel_batch` if asked to stop. Report borderline or missing scores and any manual inclusion decisions separately from the automated Validator results.
