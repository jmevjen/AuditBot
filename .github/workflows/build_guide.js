const {
  Document, Packer, Paragraph, TextRun, HeadingLevel, Table, TableRow,
  TableCell, WidthType, ShadingType, AlignmentType, BorderStyle,
  LevelFormat, convertInchesToTwip,
} = require("docx");

const US_LETTER = { width: 12240, height: 15840 };

const numbering = {
  config: [
    {
      reference: "step-list",
      levels: [
        { level: 0, format: LevelFormat.DECIMAL, text: "%1.", alignment: AlignmentType.START,
          style: { paragraph: { indent: { left: convertInchesToTwip(0.35), hanging: convertInchesToTwip(0.25) } } } },
      ],
    },
    {
      reference: "bullet-list",
      levels: [
        { level: 0, format: LevelFormat.BULLET, text: "•", alignment: AlignmentType.START,
          style: { paragraph: { indent: { left: convertInchesToTwip(0.35), hanging: convertInchesToTwip(0.25) } } } },
      ],
    },
  ],
};

function h1(text) {
  return new Paragraph({ text, heading: HeadingLevel.HEADING_1, spacing: { before: 320, after: 160 } });
}
function h2(text) {
  return new Paragraph({ text, heading: HeadingLevel.HEADING_2, spacing: { before: 240, after: 120 } });
}
function p(text, opts = {}) {
  return new Paragraph({ children: [new TextRun({ text, ...opts })], spacing: { after: 120 } });
}
function step(text) {
  return new Paragraph({
    children: [new TextRun(text)],
    numbering: { reference: "step-list", level: 0 },
    spacing: { after: 100 },
  });
}
function bullet(text) {
  return new Paragraph({
    children: [new TextRun(text)],
    numbering: { reference: "bullet-list", level: 0 },
    spacing: { after: 60 },
  });
}
function code(text) {
  return new Paragraph({
    children: [new TextRun({ text, font: "Consolas", size: 20 })],
    spacing: { after: 120 },
    shading: { type: ShadingType.CLEAR, fill: "F2F2F2" },
  });
}
function note(text) {
  return new Paragraph({
    children: [new TextRun({ text: "Note: ", bold: true }), new TextRun(text)],
    spacing: { after: 160 },
    border: { left: { style: BorderStyle.SINGLE, size: 12, color: "999999", space: 8 } },
  });
}

function cell(text, opts = {}) {
  return new TableCell({
    width: { size: opts.width || 2500, type: WidthType.DXA },
    shading: opts.header ? { type: ShadingType.CLEAR, fill: "E8E8E8" } : undefined,
    children: [new Paragraph({ children: [new TextRun({ text, bold: !!opts.header })] })],
  });
}

function table(headers, rows, widths) {
  return new Table({
    width: { size: widths.reduce((a, b) => a + b, 0), type: WidthType.DXA },
    columnWidths: widths,
    rows: [
      new TableRow({ children: headers.map((h, i) => cell(h, { header: true, width: widths[i] })) }),
      ...rows.map((r) => new TableRow({ children: r.map((c, i) => cell(c, { width: widths[i] })) })),
    ],
  });
}

const doc = new Document({
  numbering,
  sections: [
    {
      properties: { page: { size: US_LETTER, margin: { top: 1440, bottom: 1440, left: 1440, right: 1440 } } },
      children: [
        new Paragraph({ text: "Article Audit Tool", heading: HeadingLevel.TITLE, spacing: { after: 80 } }),
        new Paragraph({
          children: [new TextRun({ text: "Setup & Testing Guide — Vertex AI (Gemini + Claude)", italics: true, size: 26 })],
          spacing: { after: 320 },
        }),

        h1("1. What This Is"),
        p(
          "An automated pipeline that reads the biweekly internal release notes, extracts each feature into a normalized structure, retrieves the knowledge-base articles most likely affected, and asks Claude to recommend keeping, updating, removing, or creating KB content. It runs in two model stages on Vertex AI:"
        ),
        table(
          ["Stage", "Job", "Model", "Why"],
          [
            ["1 — Extraction", "Parse patch notes into structured fields", "Gemini 3.1 Flash-Lite", "Cheapest current tier; simple, high-volume, low-complexity parsing"],
            ["2 — Audit", "Reason about KB impact per feature", "Claude Sonnet 5", "Strongest structured reasoning for judgment calls (update vs. remove vs. leave alone)"],
          ],
          [1400, 2800, 1900, 3260]
        ),
        p(""),
        p("Supporting pieces:"),
        bullet("KB snapshot/backup — a versioned, point-in-time copy of the knowledge base, pulled on the same cadence as the audit. This is what gets embedded and diffed, never the live/editable KB directly."),
        bullet("KB embeddings — vector representations of the snapshot (Gemini's embedding model), refreshed incrementally so only changed articles get re-embedded each cycle."),
        bullet("Structured report — the final audit_report.json: one entry per feature, with per-article recommendations and reasoning."),

        h1("2. Initial Setup"),
        h2("2.1 GCP project and billing"),
        step("Install the gcloud CLI if you don't have it, then run gcloud auth login."),
        step("Create (or select) a GCP project: gcloud projects create <PROJECT_ID> --set-as-default."),
        step("Link a billing account: gcloud beta billing projects link <PROJECT_ID> --billing-account=<BILLING_ACCOUNT_ID>."),
        step("Enable the Vertex AI API: gcloud services enable aiplatform.googleapis.com."),

        h2("2.2 Enable the models you'll use"),
        p("Gemini models are available as soon as the Vertex AI API is enabled — no extra step. Claude models are a partner/marketplace offering and are not turned on automatically."),
        step("In the Cloud Console, go to Vertex AI > Model Garden."),
        step("Search “Claude”, open Claude Sonnet 5 (and Claude Haiku 4.5 if you want a cheaper fallback tier later), and accept the terms to enable each for this project."),
        note("There is currently no gcloud CLI equivalent for enabling a partner model — this has to be done once per project in the console."),

        h2("2.3 Service account and authentication"),
        step("Create a dedicated service account for the pipeline: gcloud iam service-accounts create article-audit-runner."),
        step("Grant it access: gcloud projects add-iam-policy-binding <PROJECT_ID> --member=\"serviceAccount:article-audit-runner@<PROJECT_ID>.iam.gserviceaccount.com\" --role=\"roles/aiplatform.user\"."),
        step("For local development, run gcloud auth application-default login under your own account instead of a key file."),
        step("For scheduled/production runs, prefer Workload Identity Federation (GKE, Cloud Run, GitHub Actions) over a downloaded service-account key. If a key file is unavoidable, treat it like a password — never commit it."),

        h2("2.4 Environment and dependencies"),
        p("Copy .env.example to .env and fill in your project ID. Key variables:"),
        table(
          ["Variable", "Purpose"],
          [
            ["GOOGLE_CLOUD_PROJECT", "Your GCP project ID"],
            ["GOOGLE_CLOUD_LOCATION", "global recommended — avoids regional rollout gaps for newer Gemini models"],
            ["GOOGLE_GENAI_USE_VERTEXAI", "True — routes the google-genai SDK to Vertex instead of the consumer Gemini API"],
            ["GEMINI_MODEL", "gemini-3.1-flash-lite (Stage 1)"],
            ["CLAUDE_MODEL", "claude-sonnet-5 (Stage 2)"],
            ["CLAUDE_VERTEX_REGION", "global — no pricing premium, highest availability"],
            ["EMBEDDING_MODEL", "gemini-embedding-001 — must be identical in kb_embeddings.py and audit_agent.py"],
          ],
          [3200, 6160]
        ),
        p(""),
        code("pip install -r requirements.txt"),

        h2("2.5 KB snapshot automation"),
        p(
          "Set up a scheduled export of the live knowledge base into a timestamped snapshot directory (or git repo, if you want human-readable diffs) before anything else touches it. This is what kb_embeddings.py reads from — never point it at the live, editable KB."
        ),
        bullet("Trigger on the same biweekly cadence as the release notes, or nightly if you want tighter granularity."),
        bullet("Pull articles via whatever API your KB platform exposes; write one file per article, named by article ID, into the snapshot directory."),
        bullet("Keep prior snapshots (don't overwrite) so you always have a rollback point before applying any agent-suggested edit or removal."),
        bullet("Only re-embed articles whose content hash changed since the last snapshot — kb_embeddings.py already does this automatically."),

        h1("3. Running the Pipeline"),
        step("Build/refresh KB embeddings from the snapshot: python kb_embeddings.py --kb-dir ./kb_snapshot --out kb_embeddings.json"),
        step("Parse the latest release notes into structured features: python parse_patch_notes.py release_notes.md  (writes extracted_features.json)"),
        step("Run the audit: python audit_agent.py --features extracted_features.json --kb-embeddings kb_embeddings.json --out audit_report.json"),
        step("Review audit_report.json — every entry has an article_id (or null for a proposed new article), a recommended_action, and reasoning. Nothing here has touched the live KB; this is a recommendation file."),

        h1("4. Testing Guide — Validate Before You Automate"),
        p(
          "Do not point this at a live, unattended schedule until it has been run manually against real data and the output has been checked by a person. Work through these in order; each one is cheap and catches a different failure mode."
        ),

        h2("4.1 Chunking accuracy"),
        step("Run parse_patch_notes.py against one real, already-published release notes doc."),
        step("Count the '## ' feature sections in the source doc by hand and confirm extracted_features.json has the same number of entries."),
        step("Spot-check 3-5 entries against the source text — module, change_type, impact_tier, pain points, and benefits should match what's actually written, not be inferred or invented."),

        h2("4.2 Retrieval quality"),
        step("Pick 2-3 features you already know should map to a specific existing KB article (because the release notes explicitly reference it, or you know the product area)."),
        step("Run the embedding + retrieval step alone and confirm that known article shows up in the top-5 candidates. If it doesn't, the embedding model, chunking, or top-K value needs adjusting before Claude ever sees the data."),

        h2("4.3 Audit reasoning"),
        step("Choose a past feature you know clearly deprecated or changed an existing KB article's behavior."),
        step("Run audit_agent.py on just that feature and confirm the recommended_action and reasoning make sense — and specifically confirm flag_for_removal only fires when the release notes actually say the old behavior no longer applies, not on a guess."),
        step("Run the same input 3 times and compare outputs. The tool-call schema should always validate; the recommended action should stay consistent. Flag any instability now, not after automation is live."),

        h2("4.4 Cost sanity check"),
        step("Sum the input/output token usage reported in each API response across your test run."),
        step("Multiply by your typical biweekly feature count and compare against the per-model cost estimates in your pricing sheet. Confirm the hybrid Gemini + Claude routing is actually landing where you expected before scaling up."),

        h2("4.5 Rollback check"),
        step("Confirm the KB snapshot step produces something you can actually restore from — do one test restore now, before you're relying on it under time pressure."),

        h2("4.6 Shadow mode (recommended before full automation)"),
        step("Run the full pipeline for 1-2 real biweekly cycles on a schedule, but only produce audit_report.json — do not auto-apply any suggested edit or removal."),
        step("Have a person review every finding against the report for those cycles."),
        step("Only after two clean cycles with no surprising or wrong recommendations, wire the pipeline into an unattended schedule (Cloud Scheduler, a scheduled Cowork task, or your CI system)."),

        p(""),
        note(
          "Removal suggestions are the highest-risk output this tool produces. Keep a human in the loop on flag_for_removal outcomes even after the rest of the pipeline is trusted and automated."
        ),
      ],
    },
  ],
});

Packer.toBuffer(doc).then((buf) => require("fs").writeFileSync("Article_Audit_Tool_Setup_and_Testing_Guide.docx", buf));
