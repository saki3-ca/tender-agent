# ACNABIN Tender Monitoring

Monitors the tender, procurement and notice pages of **banks** and **NGOs / development organizations** in Bangladesh and answers one question:

> What active tenders are the monitored organizations publishing, and which of them matter to ACNABIN?

```
Home
 ├── Bank   ── General  (all active bank tenders)
 │          └─ Priority (active + relevant to ACNABIN; IFRS 9 / ECL flagged)
 ├── NGO    ── General  (all active NGO tenders)
 │          └─ Priority (active + relevant to ACNABIN)
 └── IT Services ── General  (all active IT tenders, from any bank, NGO or government body)
                 └─ Priority (IT work ACNABIN or an MoU IT partner can deliver)
```

- **General** = every *active* opportunity found on a monitored source, whatever the subject (furniture, IT equipment, construction, audit…).
- **Priority** = active **and** relevant to ACNABIN's services: audit & assurance, IT/IS audit, accounting & financial reporting, IFRS / IFRS 9 / ECL, risk & internal control, tax & VAT, financial & management advisory, professional training.
- **IFRS 9 / ECL** is a Priority signal, not the definition of Priority. The 30 IFRS 9 target banks are all monitored for *every* tender, and IFRS 9 / ECL notices are flagged.

## How a run works

```
config/sources.json → fetch page → extract listings → read notice page / tender PDF
  → dates (publication, deadline) → open/closed status → ACTIVE? → General
  → ACNABIN relevance → Priority (+ IFRS 9 flag) → de-duplicate → Supabase → dashboard
```

All logic is deterministic (no LLM calls). Code lives in `app/`:

| Module | Responsibility |
|---|---|
| `app/pipeline.py` | One monitoring run; ties the steps together |
| `app/crawler/crawler.py` | HTTP fetching, politeness delay, detection of 404 / soft-404 / bot-challenge pages |
| `app/parsers/html_parser.py` | Tender tables (columns identified from headers), link listings, detail cards |
| `app/parsers/document_parser.py` | Text of the first pages of PDF / DOCX / XLSX notices (OCR when Tesseract is installed) |
| `app/parsers/date_cleaner.py` | Date parsing and labelling (deadline vs publication date) |
| `app/classification/status.py` | Closed / cancelled / awarded detection and the ACTIVE rule |
| `app/classification/relevance.py` | Priority categories and IFRS 9 / ECL detection, driven by `config/relevance.json` |
| `app/classification/dedupe.py` | Stable tender ids and duplicate merging |
| `app/db/supabase.py` | Storage (`tenders`, `source_status`, `runs`) |
| `app/alerts/telegram.py` | Optional Telegram message for each newly found Priority tender |
| `app/alerts/email.py` | Optional email (one per run) listing newly found Priority tenders |

### IT Services

A tender is an **IT tender** (`is_it`) when its title / notice text is about IT (software, ICT services or equipment, networking, cyber security, data centre, web, ERP…; `config/relevance.json` → `it.subject`), or when it comes from an IT source (`"it_source": true`: Alltender ICT and software categories, BCC, ICT Division). An IT tender keeps its organization's section, so a bank's software RFP appears under both Bank and IT Services.

**IT Priority** (`it_priority`) = an IT tender that ACNABIN can bid for, alone or with an MoU partner (`it.capabilities`; the partner is shown on the dashboard):

| Capability | Delivered by |
|---|---|
| IT / IS audit & assurance (IS audit, ITGC, IT risk…) | ACNABIN |
| Security compliance (PCI DSS, SWIFT CSP, ISO 27001, privacy, NIST, AI governance) | ACNABIN + CipherShield (PCI DSS QSA) |
| IT advisory & digital transformation (IT/ICT consultancy, IT governance, ERP selection, SRS, BPR…) | ACNABIN |
| Cyber security services (VAPT, red team, managed SOC, SIEM, vCISO, forensics…) | CipherShield |
| Software development & implementation (custom software, web / mobile apps, ERP/MIS, digital lending, AI…) | Brain Station 23 |

Equipment supply (laptops, servers, CCTV), connectivity and vendor enlistments stay General. Bank / NGO Priority is unchanged (ACNABIN's own services). To add an MoU partner, add a capability with its `partner` name and phrases.

### Active rule

A tender is **active** when its status is open and

1. it has a deadline and the deadline has not passed, **or**
2. no deadline is stated and it was published within the last **7 days**, **or**
3. no date is stated at all, but it newly appeared on a page that was already being monitored, within the last 7 days.

A stated deadline always decides (a past deadline is expired even if the notice is recent). Notices marked closed, cancelled, withdrawn or awarded are never active. The rule is evaluated at query time by the `v_active_tenders` view, so tenders expire automatically; nothing is tied to a fixed date.

### Dates

Dates are parsed into real dates (`05/10/2026`, `2026-10-05`, `05 Oct 2026`, `October 5, 2026`, `01-Oct-2026`, Bangla digits and month names). Numeric dates are read day-first (Bangladesh convention). A date only counts as a deadline or a publication date when a label says so ("Closing Date", "Last date of submission", "Published", "Date:" on a memo, table column headers…). If no date can be found, the field stays empty; dates are never estimated.

### Relevance

`config/relevance.json` holds every phrase list and can be edited without touching code:

- `categories`: per service area, `phrases` (matched on the title and listing/notice text) and `document_phrases` (specific phrases also matched in tender documents, e.g. "appointment of external auditor"). Generic words like "audit" are deliberately **not** matched in PDF text, because bidding documents always mention "audited financial statements", "VAT registration" etc.
- `ifrs9.strong`: terms that alone indicate IFRS 9 work (IFRS 9 / IFRS-9 / IFRS9, Expected Credit Loss, ECL model / methodology / validation, financial instrument impairment…).
- `ifrs9.contextual`: generic terms (ECL, PD, LGD, impairment model, credit risk model) that only count with IFRS 9 context nearby. "Credit officer recruitment" or "loan collection services" are not IFRS 9.
- `exclusions`: phrases removed before matching (energy audit, audited financial statements, Audit Department, Oracle Audit Vault…).
- `priority_veto`: titles that are never Priority (recruitment, vacancies, sale of old assets, auctions).
- `closed_status`: wording that marks a notice as closed / cancelled / awarded.

## Configuration

| File | Content |
|---|---|
| `config/ifrs9_banks.json` | The fixed list of **30 IFRS 9 target banks** (startup fails if it is not exactly 30) |
| `config/organizations.json` | Organization names, types and sectors (bank / NGO) |
| `config/sources.json` | Tender pages to crawl. Options: `verify_ssl`, `requires_js` (render with Playwright), `country_filter` (global INGO pages: keep only Bangladesh notices), `enabled` + `note` |
| `config/relevance.json` | Relevance rules (see above) |
| `config/settings.yaml` | Active window (7 days), crawler limits, run budget |

### Aggregator: Bdjobs Tender/EOI

`src_agg_bdjobs` reads the JSON feed behind the Tender/EOI section of [bdjobs.com/h/](https://bdjobs.com/h/) (`"type": "bdjobs_json"`). It covers many NGOs, INGOs and UN agencies whose own websites have no usable tender page. Each notice is attributed to the organization that published it (matched to `config/organizations.json` by name; unknown organizations are added as new ones, financial institutions under Bank). The dashboard marks these rows "via Bdjobs.com". When the same notice is also found on the organization's own page (same organization, same deadline, matching title), only the official copy is shown.

### Subscription: Alltender.com

`src_agg_alltender` signs in to ACNABIN's Alltender account (`ALLTENDER_USER` / `ALLTENDER_PASSWORD`, GitHub Actions secrets) and reads its **My Tenders** list, which Alltender filters by the account's preference profile ("CA Firm"). Only the list pages are read (no detail pages or documents), at most every 6 hours (`min_interval_hours`; a run with `--source` ignores the interval). Bank and NGO / international-organization tenders are kept; government tenders are outside the dashboard's scope and are skipped. Each tender is attributed to the calling organization (Alltender's "Department", or the organization named in "Tender Caller" for catch-all departments such as "Others NGO").

The IT Services page also reads Alltender's ICT (64) and software (69) sub-category lists, signed in (`"type": "alltender_category"`); there, government tenders are kept under IT Services.

Alltender's terms do not allow republishing its content, so these tenders are stored with `members_only = true` and the database policy shows them **only to signed-in admin users** (the dashboard shows a "sign in" hint otherwise). They are marked "via Alltender".

Aggregator copies (Bdjobs, Alltender) of a notice that is also on the organization's own page are removed, including across runs: the monitor compares new notices with the stored ones and deletes the aggregator copy.

### Admin page (add or correct URLs without editing files)

Dashboard → **Admin** (`admin.html`). After signing in you can:

- **Add a tender page**: enter the URL, pick an existing organization (or "New organization…" with a name and Bank/NGO section), and set options (needs JavaScript, ignore SSL errors, keep only Bangladesh notices).
- **Correct a broken source**: every source that failed or showed no notices in the last run is listed; enter the real URL and save.
- **Manage** what was added: see the result of its last check, switch monitoring on/off, or remove it (a removed correction falls back to the address in `config/sources.json`).

**Run now** starts a monitoring run immediately (instead of waiting for the hourly schedule) and shows its progress. It calls the Supabase Edge Function `run-monitor` (`supabase/functions/run-monitor`), which checks that the caller is an admin and then starts the `monitor.yml` workflow on GitHub. One-time setup: create a GitHub fine-grained token for this repository with **Actions: Read and write**, then `supabase secrets set GH_DISPATCH_TOKEN=<token>`. Deploy changes with `supabase functions deploy run-monitor --no-verify-jwt`.

**Standalone admin run (outside the Task Tracker portal).** The Admin page is normally reached through the Task Tracker portal as an Admin. Opened directly (not embedded), the page shows a code-based login that unlocks the "Run Scraper Now" button without needing the portal. Set the code once as a Supabase function secret, then redeploy:

```bash
supabase secrets set ADMIN_STANDALONE_CODE=<your-code>
supabase functions deploy run-monitor --no-verify-jwt
```

Standalone access is limited to launching the crawler run (the add / correct / manage panels stay portal-only and require the Task Tracker admin token).

Entries are stored in the `admin_sources` table and merged with `config/sources.json` at the start of every run. Only Task Tracker Admins can change them. The Admin tab appears (right of Source Status) only inside the Task Tracker portal for an Admin; the portal gives the page a short-lived bridge token, and the `ta_admin_*` database functions verify it with the Task Tracker before every read or change (`supabase/migrations/20261008000009_tracker_admin_bridge.sql`). There is no separate admin sign-in.

To give someone access, make them an Admin in the Task Tracker.

### Keeping sources healthy

Many organizations move their tender pages. Every run records each source's result in `source_status` (dashboard → **Sources**). To repair broken sources:

```bash
python scripts/check_sources.py            # all sources
python scripts/check_sources.py --sector NGO
```

The script checks every configured page and, for broken or empty ones, lists tender/procurement pages linked from the organization's **own homepage**, with how many listings each yields. Review the candidates and update `config/sources.json`. URLs are never constructed by guesswork. The same check runs weekly in GitHub Actions (`weekly.yml`) and uploads the report.

Disabled sources carry a `note` saying why. Each run removes the stored status of disabled or removed sources, so the Sources page only lists what is actually monitored. Sites behind bot protection (IFIC, Pubali, IOM) are disabled, not bypassed; their notes say "CHECK MANUALLY" with the link.

**Government tenders (BPPA).** `src_bppa_adv_services` / `src_bppa_adv_goods` read the public BPPA advertisement lists, which carry the consultancy / REoI / RFP notices of all government bodies, including state-owned banks (Rupali, Sonali, Janata, Agrani…). No login is needed (the e-GP homepage itself stays disabled).

**Office PC sources.** Some Bangladeshi sites never answer GitHub's servers (Janata Bank and Islami Bank timed out on every run) but load normally from a PC in Bangladesh. They are marked `"office_pc": true`; the GitHub run skips them and an office PC reads them hourly with `python run_monitor.py --office-pc`. Step-by-step setup from zero: [docs/OFFICE_PC_SETUP.md](docs/OFFICE_PC_SETUP.md). Check it with `python scripts/pc_status.py`; GitHub alerts by Telegram/email when the PC stops.

## Running

```bash
pip install -r requirements.txt
python -m playwright install chromium     # only needed for sources with requires_js

python run_monitor.py                     # all sources, writes to Supabase if configured
python run_monitor.py --sector NGO        # one sector
python run_monitor.py --source src_07_sonali_tender
python run_monitor.py --local             # do not write to Supabase; writes data/local_run.json

pytest                                    # test suite
```

Environment variables: see `.env.example` (`SUPABASE_URL`, `SUPABASE_SERVICE_ROLE_KEY`, optional Telegram and email).

### Email alerts

When a run finds Priority tenders that were not seen before, one email lists them (earliest deadline first, IFRS 9 / ECL marked). Each tender is emailed only once. Tenders found on the first crawl of a page (baseline) are not emailed. Set these GitHub Actions secrets:

| Secret | Value |
|---|---|
| `SMTP_USER` | Sending Gmail address |
| `SMTP_PASSWORD` | A Gmail **app password** for that account (Google Account → Security → 2-Step Verification → App passwords), not the normal password |
| `ALERT_EMAIL_TO` | Recipients, comma-separated |
| `SMTP_HOST`, `SMTP_PORT` | Optional; default `smtp.gmail.com`, `587` (use another provider's values if not Gmail) |

### Database

Apply migrations with the Supabase CLI (`supabase db push`). `20261005000004_tenders_general_priority.sql` creates:

- `tenders`: one row per notice (organization, title, description, reference, published date, deadline, status, priority, IFRS 9 flag, categories, matched keywords, source page, notice/document link)
- `source_status`: last result per source
- `v_active_tenders`: active tenders only (the dashboard reads this)
- `v_last_run`: time of the last completed run

The tables and views of the previous design (`opportunities`, `v_general_market`, …) are left in place and are no longer used; they can be dropped once the new dashboard is deployed.

### Automation (GitHub Actions)

- `monitor.yml`: hourly 08:00–20:00 and at 00:00 Asia/Dhaka; runs `run_monitor.py --no-epaper`
- `epaper.yml`: newspaper e-papers at 07:30 Asia/Dhaka (retry at 11:30 for papers that failed); runs `run_monitor.py --epaper --paper-group K/4` on four machines at once, each with a quarter of the papers. Every page is read by Gemini (`GEMINI_API_KEY`), which takes 10–30 minutes. A paper whose pages could not be read is reported as an error on the Sources page (`GEMINI_FAILED`, `NO_PAGES`, `BLOCKED`), not as "no listings". Gemini's free tier allows 20 requests per model per day, which is less than one day of editions (~100 pages); with only a free key, some papers will show `GEMINI_FAILED … quota used up`.
- Jugantor and Bangladesh Pratidin (`"pc_browser": true`) serve their edition pages to browsers only (Cloudflare), so they are read in a real Chrome window. `epaper.yml` does this on its own: it installs the browser and starts the job under a virtual display (`xvfb-run`), so no PC or terminal is needed. To test just these two, run the workflow manually (Actions → Daily E-Paper Tenders → Run workflow → tick "Only Jugantor and Bangladesh Pratidin"). If the Sources page shows `BLOCKED` for them, Cloudflare is refusing GitHub's IP address even for a real browser: add a repository secret `EPAPER_PROXY_URL` (a residential proxy, `http://user:pass@host:port`) and the browser and image downloads use it. Fallback: the Windows Task Scheduler task "ACNABIN E-Paper (Jugantor, Pratidin)" can still run `python run_monitor.py --pc-browser` on an office PC (`EPAPER_CHROME_PATH` selects a specific Chrome). That command also reads the papers marked `"local_pc": true` (Samakal, Observer, New Age), which refuse GitHub's servers, and always gets at least 60 minutes, whatever `RUN_TIME_BUDGET_MINUTES` says in `.env`. Log: `data/pc_browser.log`.
- `weekly.yml`: Sunday source health check (`scripts/check_sources.py`)
- `tests.yml`: test suite on every push
- `deploy-dashboard.yml`: deploys `dashboard/` to Cloudflare Pages on changes
- `keepalive.yml`: keeps the free Supabase project awake

### Dashboard

Static pages in `dashboard/` (`index.html`, `bank.html`, `ngo.html`, `it.html`, `sources.html`, `admin.html`) reading Supabase with the public anon key (`dashboard/js/config.js`). Filters: search, organization, category, deadline window, publication date, and on Bank: IFRS 9 / ECL only and 30 target banks only. Results can be exported to CSV.
