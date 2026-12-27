// Curated offline news & release notes for the ReproCrowd Home screen.
export interface NewsItem {
  date: string;
  tag: string;
  title: string;
  body: string;
  url?: string;
}

export const HOME_NEWS: NewsItem[] = [
  {
    date: "2026-12",
    tag: "Extraction",
    title: "Explicit paper extraction stage before checks",
    body: "Papers now share a single extracted results stage with immutable snapshots. Computational, descriptive, and recreation checks all start from the same reviewed snapshot so target comparisons stay consistent across tracks.",
  },
  {
    date: "2026-12",
    tag: "Provenance",
    title: "Pure AI and Edited AI run badges",
    body: "Every automated run records a local provenance log showing whether results came straight from an AI workflow or included manual edits. Editing a Pure AI run now warns before changing its badge, with an option to remember your preference.",
  },
  {
    date: "2026-11",
    tag: "Isolation",
    title: "OS-sandboxed execution for original code",
    body: "Track A checks execute authors' scripts inside OS sandboxing where supported (bubblewrap on Linux, Seatbelt on macOS), keeping private folders and credentials hidden from study code.",
  },
  {
    date: "2026-11",
    tag: "PDFs",
    title: "Built-in Docling setup for structured PDF tables",
    body: "When starting from a local PDF without JATS XML, ReproCrowd can install Docling into the app data folder so section structure and table rows stay intact.",
  },
  {
    date: "2026-10",
    tag: "Sharing",
    title: "GitHub pilot gallery and Zenodo deposits",
    body: "Completed packages can be exported as shareable archives, submitted as unreviewed GitHub pilots for community feedback, or deposited as citable records on Zenodo (sandbox or live).",
    url: "https://forrt.org/reprocrowd/",
  },
];

export interface HomeLink {
  label: string;
  hint: string;
  url: string;
}

export const HOME_LINKS: HomeLink[] = [
  { label: "About ReproCrowd", hint: "FORRT project overview", url: "https://forrt.org/reprocrowd/" },
  { label: "Pilot Gallery", hint: "Browse community reproductions", url: "https://github.com/forrtproject/reprocrowd-pilots" },
  { label: "Source & Issues", hint: "forrtproject/reprocrowd-app", url: "https://github.com/forrtproject/reprocrowd-app" },
  { label: "FORRT", hint: "Framework for Open and Reproducible Research Training", url: "https://forrt.org/" },
];
