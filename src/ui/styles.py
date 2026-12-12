LIGHT_CSS = """
<style>
    /* ── SAP-inspired Design Tokens (Light) ───────────────────────────── */
    :root {
        --sap-blue:        #0070f2;
        --sap-blue-dark:   #005abf;
        --sap-blue-bg:     rgba(0, 112, 242, 0.08);
        --sap-blue-bg2:    rgba(0, 112, 242, 0.14);
        --sap-brand-dark:  #1a2733;
        --sap-bg:          #f5f7fa;
        --sap-surface:     #ffffff;
        --sap-border:      #d4dae4;
        --sap-green:       #107e3e;
        --sap-green-bg:    rgba(16, 126, 62, 0.10);
        --sap-amber:       #c87400;
        --sap-amber-bg:    rgba(200, 116, 0, 0.10);
        --sap-red:         #bb0000;
        --sap-red-bg:      rgba(187, 0, 0, 0.08);
        --sap-purple:      #6914d0;
        --sap-purple-bg:   rgba(105, 20, 208, 0.08);
        --sap-text:        #32363a;
        --sap-muted:       #6a7a8c;
        --sap-shadow:      0 2px 10px rgba(0, 0, 0, 0.07);
        --sap-radius:      10px;
    }

    /* ── App Background ─────────────────────────────────────────────────── */
    .stApp {
        background-color: var(--sap-bg);
    }

    /* ── Sidebar ────────────────────────────────────────────────────────── */
    .stSidebar {
        background-color: var(--sap-surface) !important;
        border-right: 1px solid var(--sap-border) !important;
    }

    /* Main sidebar sections — give breathing room between them */
    section[data-testid="stSidebar"] > div > [data-testid="stVerticalBlock"] {
        gap: 0.55rem !important;
    }
    /* Nav items inside expanders — tight list, no wasted vertical space */
    section[data-testid="stSidebar"] [data-testid="stExpander"] [data-testid="stVerticalBlock"] {
        gap: 2px !important;
    }
    section[data-testid="stSidebar"] [data-testid="stExpander"] .element-container {
        margin-bottom: 0 !important;
        margin-top: 0 !important;
    }

    /* ── All sidebar buttons: left-align, compact, no box decoration ───── */
    section[data-testid="stSidebar"] .stButton > button {
        display: flex !important;
        align-items: center !important;
        justify-content: flex-start !important;
        text-align: left !important;
        padding: 0.38rem 0.75rem !important;
        min-height: unset !important;
        height: auto !important;
        width: 100% !important;
        border-radius: 0 6px 6px 0 !important;
        box-shadow: none !important;
        transform: none !important;
        transition: background 0.12s ease, border-color 0.12s ease !important;
    }
    /* Inner markdown container inside button */
    section[data-testid="stSidebar"] .stButton > button [data-testid="stMarkdownContainer"] {
        display: flex !important;
        align-items: center !important;
        justify-content: flex-start !important;
        width: 100% !important;
        text-align: left !important;
    }
    section[data-testid="stSidebar"] .stButton > button [data-testid="stMarkdownContainer"] p {
        text-align: left !important;
        margin: 0 !important;
        line-height: 1.4 !important;
    }

    /* Active (primary) nav button */
    section[data-testid="stSidebar"] button[data-testid="baseButton-primary"],
    section[data-testid="stSidebar"] .stButton > button[kind="primary"] {
        background: var(--sap-blue-bg) !important;
        color: var(--sap-blue) !important;
        border: none !important;
        border-left: 3px solid var(--sap-blue) !important;
        font-weight: 700 !important;
    }
    section[data-testid="stSidebar"] button[data-testid="baseButton-primary"]:hover,
    section[data-testid="stSidebar"] .stButton > button[kind="primary"]:hover {
        background: var(--sap-blue-bg2) !important;
    }

    /* Inactive (secondary) nav button */
    section[data-testid="stSidebar"] button[data-testid="baseButton-secondary"],
    section[data-testid="stSidebar"] .stButton > button:not([kind="primary"]) {
        background: transparent !important;
        color: var(--sap-text) !important;
        border: none !important;
        border-left: 3px solid transparent !important;
        font-weight: 400 !important;
    }
    section[data-testid="stSidebar"] button[data-testid="baseButton-secondary"]:hover,
    section[data-testid="stSidebar"] .stButton > button:not([kind="primary"]):hover {
        background: var(--sap-blue-bg) !important;
        border-left-color: rgba(0, 112, 242, 0.4) !important;
        color: var(--sap-blue) !important;
    }

    /* ── Sidebar expander section headers */
    section[data-testid="stSidebar"] [data-testid="stExpander"] {
        border: none !important;
        background: transparent !important;
    }
    section[data-testid="stSidebar"] [data-testid="stExpander"] summary {
        font-size: 0.75rem !important;
        font-weight: 700 !important;
        color: var(--sap-muted) !important;
        text-transform: uppercase;
        letter-spacing: 0.08em;
        padding: 0.3rem 0 !important;
    }
    section[data-testid="stSidebar"] [data-testid="stExpander"] summary:hover {
        color: var(--sap-blue) !important;
    }

    /* Scan type sub-labels inside expanders */
    .guru-scan-label {
        font-size: 0.68rem;
        font-weight: 700;
        color: var(--sap-muted);
        text-transform: uppercase;
        letter-spacing: 0.08em;
        padding: 0.5rem 0.5rem 0.15rem;
        margin-top: 0.1rem;
        border-top: 1px solid var(--sap-border);
        display: block;
    }
    .guru-scan-label:first-of-type,
    .guru-scan-label-first {
        border-top: none;
        padding-top: 0.15rem;
    }

    /* ── Typography ─────────────────────────────────────────────────────── */
    h1, h2, h3, h4 {
        color: var(--sap-brand-dark);
    }

    /* ── Primary buttons (outside sidebar) ──────────────────────────────── */
    .stButton > button[kind="primary"],
    button[data-testid="baseButton-primary"] {
        background: var(--sap-blue) !important;
        color: white !important;
        border: none !important;
        border-radius: 6px !important;
        font-weight: 600 !important;
        transition: background 0.15s ease, box-shadow 0.15s ease !important;
    }
    .stButton > button[kind="primary"]:hover,
    button[data-testid="baseButton-primary"]:hover {
        background: var(--sap-blue-dark) !important;
        box-shadow: 0 4px 14px rgba(0, 112, 242, 0.3) !important;
        transform: translateY(-1px);
    }

    /* Secondary buttons */
    .stButton > button:not([kind="primary"]) {
        border-radius: 6px !important;
        border: 1px solid var(--sap-border) !important;
        color: var(--sap-text) !important;
    }

    /* ── Inputs ──────────────────────────────────────────────────────────── */
    .stTextInput > div > div > input,
    .stTextArea > div > div > textarea {
        border-radius: 6px !important;
        border: 1px solid var(--sap-border) !important;
        background-color: var(--sap-surface) !important;
    }
    .stTextInput > div > div > input:focus,
    .stTextArea > div > div > textarea:focus {
        border-color: var(--sap-blue) !important;
        box-shadow: 0 0 0 2px var(--sap-blue-bg) !important;
    }

    /* ── Metric cards ───────────────────────────────────────────────────── */
    div[data-testid="stMetric"] {
        background: var(--sap-surface);
        border-radius: var(--sap-radius);
        padding: 1rem 1.25rem;
        box-shadow: var(--sap-shadow);
        border: 1px solid var(--sap-border);
        border-top: 3px solid var(--sap-blue);
    }
    div[data-testid="stMetricValue"] {
        color: var(--sap-blue) !important;
        font-weight: 700;
    }
    div[data-testid="stMetricLabel"] {
        color: var(--sap-muted) !important;
        font-size: 0.78rem !important;
        text-transform: uppercase;
        letter-spacing: 0.05em;
    }

    /* ── DataFrame ──────────────────────────────────────────────────────── */
    .stDataFrame {
        border-radius: 8px;
        overflow: hidden;
        box-shadow: var(--sap-shadow);
    }

    /* ── Tabs — SAP card-tab style ──────────────────────────────────────── */
    .stTabs [data-baseweb="tab-list"] {
        background: transparent !important;
        border-bottom: 2px solid var(--sap-border) !important;
        gap: 3px !important;
        padding-bottom: 0 !important;
    }
    .stTabs [data-baseweb="tab"] {
        background: #eef2f7 !important;
        border-radius: 8px 8px 0 0 !important;
        padding: 7px 18px !important;
        font-size: 0.83rem !important;
        font-weight: 600 !important;
        color: var(--sap-muted) !important;
        border: 1px solid var(--sap-border) !important;
        border-bottom: 2px solid var(--sap-border) !important;
        margin-bottom: -2px !important;
        transition: all 0.15s ease !important;
    }
    .stTabs [data-baseweb="tab"]:hover {
        background: var(--sap-blue-bg) !important;
        color: var(--sap-blue) !important;
        border-color: rgba(0, 112, 242, 0.4) !important;
    }
    .stTabs [data-baseweb="tab"][aria-selected="true"] {
        background: var(--sap-surface) !important;
        color: var(--sap-blue) !important;
        border-color: var(--sap-border) !important;
        border-bottom-color: var(--sap-surface) !important;
        border-top: 2px solid var(--sap-blue) !important;
    }
    .stTabs [data-baseweb="tab-highlight"],
    .stTabs [data-baseweb="tab-border"] {
        display: none !important;
    }

    /* ── Alerts ─────────────────────────────────────────────────────────── */
    .stAlert { border-radius: 8px !important; }

    /* ── Download buttons ───────────────────────────────────────────────── */
    .stDownloadButton > button {
        border-radius: 6px !important;
        border: 1px solid var(--sap-border) !important;
        font-weight: 500;
    }

    /* ── File uploader ──────────────────────────────────────────────────── */
    .stFileUploader {
        border-radius: 8px !important;
    }

    /* ── Progress bar ───────────────────────────────────────────────────── */
    .stProgress > div > div {
        background-color: var(--sap-blue) !important;
    }

    /* ── Selectbox ──────────────────────────────────────────────────────── */
    .stSelectbox > div > div {
        border-radius: 6px !important;
        border: 1px solid var(--sap-border) !important;
    }

    /* ── Toggle ─────────────────────────────────────────────────────────── */
    .stToggle {
        accent-color: var(--sap-blue);
    }

    /* ── Badge pills ────────────────────────────────────────────────────── */
    .guru-badge {
        display: inline-block;
        padding: 2px 9px;
        border-radius: 20px;
        font-size: 0.74rem;
        font-weight: 700;
        letter-spacing: 0.03em;
    }
    .guru-badge-green  { background: var(--sap-green-bg);  color: var(--sap-green);  }
    .guru-badge-amber  { background: var(--sap-amber-bg);  color: var(--sap-amber);  }
    .guru-badge-red    { background: var(--sap-red-bg);    color: var(--sap-red);    }
    .guru-badge-blue   { background: var(--sap-blue-bg);   color: var(--sap-blue);   }
    .guru-badge-purple { background: var(--sap-purple-bg); color: var(--sap-purple); }

    /* ── Page banner ────────────────────────────────────────────────────── */
    .guru-page-banner {
        background: linear-gradient(135deg, #0070f2 0%, #005abf 55%, #1a2733 100%);
        border-radius: var(--sap-radius);
        padding: 0.8rem 1.4rem;
        margin-bottom: 1.1rem;
        display: flex;
        align-items: center;
        justify-content: space-between;
        flex-wrap: wrap;
        gap: 0.5rem;
    }
    .guru-banner-left {
        display: flex;
        align-items: center;
        gap: 0.4rem;
    }
    .guru-banner-left .banner-breadcrumb {
        font-size: 0.75rem;
        color: rgba(255,255,255,0.65);
        font-weight: 400;
    }
    .guru-banner-left .banner-title {
        font-size: 1.05rem;
        font-weight: 700;
        color: white !important;
    }
    .guru-banner-right {
        display: flex;
        gap: 5px;
        flex-wrap: wrap;
        align-items: center;
    }
    .guru-banner-badge {
        background: rgba(255,255,255,0.18);
        color: white;
        padding: 2px 10px;
        border-radius: 20px;
        font-size: 0.72rem;
        font-weight: 600;
        border: 1px solid rgba(255,255,255,0.28);
        white-space: nowrap;
    }

    /* ── Sidebar brand header ───────────────────────────────────────────── */
    .guru-sidebar-brand {
        background: linear-gradient(135deg, #0070f2, #1a2733);
        border-radius: 8px;
        padding: 0.7rem 0.9rem;
        margin-bottom: 0.4rem;
        color: white;
        display: flex;
        align-items: center;
        gap: 0.6rem;
    }
    .guru-sidebar-brand .brand-icon {
        font-size: 1.5rem;
        line-height: 1;
    }
    .guru-sidebar-brand .brand-text .brand-title {
        font-size: 0.88rem;
        font-weight: 700;
        color: white !important;
        margin: 0;
        line-height: 1.25;
    }
    .guru-sidebar-brand .brand-text .brand-version {
        font-size: 0.68rem;
        color: rgba(255,255,255,0.65);
        margin: 0;
    }

    /* ── Mobile ─────────────────────────────────────────────────────────── */
    @media (max-width: 640px) {
        div[data-testid="column"] { min-width: 100% !important; flex: 1 1 100% !important; }
        .guru-page-banner { flex-direction: column; align-items: flex-start; }
    }
</style>
"""

DARK_CSS = """
<style>
    /* ── SAP-inspired Design Tokens (Dark) ─────────────────────────────── */
    :root {
        --sap-blue:        #388bfd;
        --sap-blue-dark:   #1f6feb;
        --sap-blue-bg:     rgba(56, 139, 253, 0.12);
        --sap-blue-bg2:    rgba(56, 139, 253, 0.20);
        --sap-brand-dark:  #c9d1d9;
        --sap-bg:          #0d1117;
        --sap-surface:     #161b22;
        --sap-border:      #30363d;
        --sap-green:       #3fb950;
        --sap-green-bg:    rgba(63, 185, 80, 0.12);
        --sap-amber:       #d29922;
        --sap-amber-bg:    rgba(210, 153, 34, 0.12);
        --sap-red:         #f85149;
        --sap-red-bg:      rgba(248, 81, 73, 0.12);
        --sap-purple:      #bc8cff;
        --sap-purple-bg:   rgba(188, 140, 255, 0.12);
        --sap-text:        #c9d1d9;
        --sap-muted:       #8b949e;
        --sap-shadow:      0 2px 10px rgba(0, 0, 0, 0.3);
        --sap-radius:      10px;
    }

    /* ── App Background ─────────────────────────────────────────────────── */
    .stApp {
        background-color: var(--sap-bg) !important;
        color: var(--sap-text) !important;
    }

    /* ── Sidebar ────────────────────────────────────────────────────────── */
    .stSidebar {
        background-color: var(--sap-surface) !important;
        border-right: 1px solid var(--sap-border) !important;
    }
    .stSidebar * {
        color: var(--sap-text) !important;
    }

    /* Main sidebar sections — give breathing room between them */
    section[data-testid="stSidebar"] > div > [data-testid="stVerticalBlock"] {
        gap: 0.55rem !important;
    }
    /* Nav items inside expanders — tight list, no wasted vertical space */
    section[data-testid="stSidebar"] [data-testid="stExpander"] [data-testid="stVerticalBlock"] {
        gap: 2px !important;
    }
    section[data-testid="stSidebar"] [data-testid="stExpander"] .element-container {
        margin-bottom: 0 !important;
        margin-top: 0 !important;
    }

    /* ── All sidebar buttons: left-align, compact, no box decoration ───── */
    section[data-testid="stSidebar"] .stButton > button {
        display: flex !important;
        align-items: center !important;
        justify-content: flex-start !important;
        text-align: left !important;
        padding: 0.38rem 0.75rem !important;
        min-height: unset !important;
        height: auto !important;
        width: 100% !important;
        border-radius: 0 6px 6px 0 !important;
        box-shadow: none !important;
        transform: none !important;
        transition: background 0.12s ease, border-color 0.12s ease !important;
    }
    /* Inner markdown container inside button */
    section[data-testid="stSidebar"] .stButton > button [data-testid="stMarkdownContainer"] {
        display: flex !important;
        align-items: center !important;
        justify-content: flex-start !important;
        width: 100% !important;
        text-align: left !important;
    }
    section[data-testid="stSidebar"] .stButton > button [data-testid="stMarkdownContainer"] p {
        text-align: left !important;
        margin: 0 !important;
        line-height: 1.4 !important;
    }

    /* Active (primary) nav button */
    section[data-testid="stSidebar"] button[data-testid="baseButton-primary"],
    section[data-testid="stSidebar"] .stButton > button[kind="primary"] {
        background: var(--sap-blue-bg) !important;
        color: var(--sap-blue) !important;
        border: none !important;
        border-left: 3px solid var(--sap-blue) !important;
        font-weight: 700 !important;
    }
    section[data-testid="stSidebar"] button[data-testid="baseButton-primary"]:hover,
    section[data-testid="stSidebar"] .stButton > button[kind="primary"]:hover {
        background: var(--sap-blue-bg2) !important;
    }

    /* Inactive (secondary) nav button */
    section[data-testid="stSidebar"] button[data-testid="baseButton-secondary"],
    section[data-testid="stSidebar"] .stButton > button:not([kind="primary"]) {
        background: transparent !important;
        color: var(--sap-text) !important;
        border: none !important;
        border-left: 3px solid transparent !important;
        font-weight: 400 !important;
    }
    section[data-testid="stSidebar"] button[data-testid="baseButton-secondary"]:hover,
    section[data-testid="stSidebar"] .stButton > button:not([kind="primary"]):hover {
        background: var(--sap-blue-bg) !important;
        border-left-color: rgba(56, 139, 253, 0.5) !important;
        color: var(--sap-blue) !important;
    }

    /* ── Sidebar expander section headers */
    section[data-testid="stSidebar"] [data-testid="stExpander"] {
        border: none !important;
        background: transparent !important;
    }
    section[data-testid="stSidebar"] [data-testid="stExpander"] summary {
        font-size: 0.75rem !important;
        font-weight: 700 !important;
        color: var(--sap-muted) !important;
        text-transform: uppercase;
        letter-spacing: 0.08em;
        padding: 0.3rem 0 !important;
    }
    section[data-testid="stSidebar"] [data-testid="stExpander"] summary:hover {
        color: var(--sap-blue) !important;
    }

    /* Scan type sub-labels inside expanders */
    .guru-scan-label {
        font-size: 0.68rem;
        font-weight: 700;
        color: var(--sap-muted);
        text-transform: uppercase;
        letter-spacing: 0.08em;
        padding: 0.5rem 0.5rem 0.15rem;
        margin-top: 0.1rem;
        border-top: 1px solid var(--sap-border);
        display: block;
    }
    .guru-scan-label:first-of-type,
    .guru-scan-label-first {
        border-top: none;
        padding-top: 0.15rem;
    }

    /* ── Typography ─────────────────────────────────────────────────────── */
    h1, h2, h3, h4 {
        color: var(--sap-blue) !important;
    }
    p, span, label, .stMarkdown {
        color: var(--sap-text) !important;
    }

    /* ── Primary buttons (outside sidebar) ──────────────────────────────── */
    .stButton > button[kind="primary"],
    button[data-testid="baseButton-primary"] {
        background: linear-gradient(135deg, var(--sap-blue-dark) 0%, var(--sap-blue) 100%) !important;
        color: white !important;
        border: none !important;
        border-radius: 6px !important;
        font-weight: 600 !important;
    }
    .stButton > button[kind="primary"]:hover,
    button[data-testid="baseButton-primary"]:hover {
        background: linear-gradient(135deg, #1158c7 0%, #2a7ae8 100%) !important;
        box-shadow: 0 4px 14px rgba(31, 111, 235, 0.4) !important;
        transform: translateY(-1px);
    }

    /* All buttons dark mode */
    .stButton > button {
        background-color: var(--sap-surface) !important;
        color: var(--sap-text) !important;
        border: 1px solid var(--sap-border) !important;
        border-radius: 6px !important;
    }

    /* ── Inputs ──────────────────────────────────────────────────────────── */
    .stTextInput > div > div > input {
        background-color: var(--sap-surface) !important;
        color: var(--sap-text) !important;
        border: 1px solid var(--sap-border) !important;
        border-radius: 6px !important;
    }
    .stTextArea > div > div > textarea {
        background-color: var(--sap-surface) !important;
        color: var(--sap-text) !important;
        border: 1px solid var(--sap-border) !important;
        border-radius: 6px !important;
    }
    .stTextInput > div > div > input:focus,
    .stTextArea > div > div > textarea:focus {
        border-color: var(--sap-blue) !important;
        box-shadow: 0 0 0 2px var(--sap-blue-bg) !important;
    }

    /* ── Selectbox ──────────────────────────────────────────────────────── */
    .stSelectbox > div > div {
        background-color: var(--sap-surface) !important;
        color: var(--sap-text) !important;
        border: 1px solid var(--sap-border) !important;
        border-radius: 6px !important;
    }

    /* ── Metric cards ───────────────────────────────────────────────────── */
    div[data-testid="stMetric"] {
        background-color: var(--sap-surface) !important;
        border-radius: var(--sap-radius) !important;
        padding: 1rem 1.25rem !important;
        border: 1px solid var(--sap-border) !important;
        border-top: 3px solid var(--sap-blue) !important;
    }
    div[data-testid="stMetric"] * {
        color: var(--sap-text) !important;
    }
    div[data-testid="stMetricValue"] {
        color: var(--sap-blue) !important;
        font-weight: 700 !important;
    }
    div[data-testid="stMetricLabel"] {
        color: var(--sap-muted) !important;
        font-size: 0.78rem !important;
        text-transform: uppercase;
        letter-spacing: 0.05em;
    }

    /* ── DataFrame ──────────────────────────────────────────────────────── */
    .stDataFrame {
        background-color: var(--sap-surface) !important;
        border-radius: 8px;
    }

    /* ── Tabs — dark SAP card-tab style ─────────────────────────────────── */
    .stTabs [data-baseweb="tab-list"] {
        background: transparent !important;
        border-bottom: 2px solid var(--sap-border) !important;
        gap: 3px !important;
        padding-bottom: 0 !important;
    }
    .stTabs [data-baseweb="tab"] {
        background: var(--sap-surface) !important;
        border-radius: 8px 8px 0 0 !important;
        padding: 7px 18px !important;
        font-size: 0.83rem !important;
        font-weight: 600 !important;
        color: var(--sap-muted) !important;
        border: 1px solid var(--sap-border) !important;
        border-bottom: 2px solid var(--sap-border) !important;
        margin-bottom: -2px !important;
        transition: all 0.15s ease !important;
    }
    .stTabs [data-baseweb="tab"]:hover {
        background: var(--sap-blue-bg) !important;
        color: var(--sap-blue) !important;
        border-color: rgba(56, 139, 253, 0.4) !important;
    }
    .stTabs [data-baseweb="tab"][aria-selected="true"] {
        background: var(--sap-bg) !important;
        color: var(--sap-blue) !important;
        border-color: var(--sap-border) !important;
        border-bottom-color: var(--sap-bg) !important;
        border-top: 2px solid var(--sap-blue) !important;
    }
    .stTabs [data-baseweb="tab-highlight"],
    .stTabs [data-baseweb="tab-border"] {
        display: none !important;
    }
    .stTabs [data-baseweb="tab-list"] {
        background-color: var(--sap-bg) !important;
    }

    /* ── Alerts ─────────────────────────────────────────────────────────── */
    .stAlert {
        border-radius: 8px !important;
        background-color: var(--sap-surface) !important;
        border: 1px solid var(--sap-border) !important;
    }
    div[data-testid="stNotificationContentSuccess"] {
        background-color: rgba(16, 126, 62, 0.15) !important;
    }
    div[data-testid="stNotificationContentError"] {
        background-color: rgba(187, 0, 0, 0.15) !important;
    }
    div[data-testid="stNotificationContentWarning"] {
        background-color: rgba(200, 116, 0, 0.15) !important;
    }
    div[data-testid="stNotificationContentInfo"] {
        background-color: rgba(56, 139, 253, 0.12) !important;
    }

    /* ── Checkboxes & Radios ────────────────────────────────────────────── */
    .stCheckbox span,
    .stRadio span {
        color: var(--sap-text) !important;
    }

    /* ── File uploader ──────────────────────────────────────────────────── */
    .stFileUploader {
        background-color: var(--sap-surface) !important;
        border: 1px dashed var(--sap-border) !important;
        border-radius: 8px !important;
    }
    .stFileUploader * {
        color: var(--sap-text) !important;
    }

    /* ── Progress bar ───────────────────────────────────────────────────── */
    .stProgress > div > div {
        background-color: var(--sap-blue) !important;
    }

    /* ── Download button ────────────────────────────────────────────────── */
    .stDownloadButton > button {
        background-color: var(--sap-surface) !important;
        color: var(--sap-blue) !important;
        border: 1px solid var(--sap-border) !important;
        border-radius: 6px !important;
    }

    /* ── HR ─────────────────────────────────────────────────────────────── */
    hr {
        border-color: var(--sap-border) !important;
    }

    /* ── Form elements ──────────────────────────────────────────────────── */
    .stForm {
        background-color: var(--sap-surface) !important;
        border: 1px solid var(--sap-border) !important;
        border-radius: 12px;
        padding: 1.5rem;
    }

    /* ── Toggle ─────────────────────────────────────────────────────────── */
    .stToggle {
        accent-color: var(--sap-blue);
    }

    /* ── Caption ────────────────────────────────────────────────────────── */
    .stCaption {
        color: var(--sap-muted) !important;
    }

    /* ── Badge pills ────────────────────────────────────────────────────── */
    .guru-badge {
        display: inline-block;
        padding: 2px 9px;
        border-radius: 20px;
        font-size: 0.74rem;
        font-weight: 700;
        letter-spacing: 0.03em;
    }
    .guru-badge-green  { background: var(--sap-green-bg);  color: var(--sap-green);  }
    .guru-badge-amber  { background: var(--sap-amber-bg);  color: var(--sap-amber);  }
    .guru-badge-red    { background: var(--sap-red-bg);    color: var(--sap-red);    }
    .guru-badge-blue   { background: var(--sap-blue-bg);   color: var(--sap-blue);   }
    .guru-badge-purple { background: var(--sap-purple-bg); color: var(--sap-purple); }

    /* ── Page banner ────────────────────────────────────────────────────── */
    .guru-page-banner {
        background: linear-gradient(135deg, #1f6feb 0%, #163a5f 55%, #0d1117 100%);
        border-radius: var(--sap-radius);
        padding: 0.8rem 1.4rem;
        margin-bottom: 1.1rem;
        display: flex;
        align-items: center;
        justify-content: space-between;
        flex-wrap: wrap;
        gap: 0.5rem;
    }
    .guru-banner-left {
        display: flex;
        align-items: center;
        gap: 0.4rem;
    }
    .guru-banner-left .banner-breadcrumb {
        font-size: 0.75rem;
        color: rgba(255,255,255,0.55);
        font-weight: 400;
    }
    .guru-banner-left .banner-title {
        font-size: 1.05rem;
        font-weight: 700;
        color: white !important;
    }
    .guru-banner-right {
        display: flex;
        gap: 5px;
        flex-wrap: wrap;
        align-items: center;
    }
    .guru-banner-badge {
        background: rgba(255,255,255,0.14);
        color: rgba(255,255,255,0.9);
        padding: 2px 10px;
        border-radius: 20px;
        font-size: 0.72rem;
        font-weight: 600;
        border: 1px solid rgba(255,255,255,0.22);
        white-space: nowrap;
    }

    /* ── Sidebar brand header ───────────────────────────────────────────── */
    .guru-sidebar-brand {
        background: linear-gradient(135deg, #1f6feb, #0d1117);
        border-radius: 8px;
        padding: 0.7rem 0.9rem;
        margin-bottom: 0.4rem;
        color: white;
        display: flex;
        align-items: center;
        gap: 0.6rem;
    }
    .guru-sidebar-brand .brand-icon {
        font-size: 1.5rem;
        line-height: 1;
    }
    .guru-sidebar-brand .brand-text .brand-title {
        font-size: 0.88rem;
        font-weight: 700;
        color: white !important;
        margin: 0;
        line-height: 1.25;
    }
    .guru-sidebar-brand .brand-text .brand-version {
        font-size: 0.68rem;
        color: rgba(255,255,255,0.6);
        margin: 0;
    }

    /* ── Mobile ─────────────────────────────────────────────────────────── */
    @media (max-width: 640px) {
        div[data-testid="column"] { min-width: 100% !important; flex: 1 1 100% !important; }
        .guru-page-banner { flex-direction: column; align-items: flex-start; }
    }
</style>
"""


# Compact, tidy spacing for every page (both themes). Streamlit's defaults leave ~1rem between every element and big
# padding around headings and dividers, which spreads a page like the strategy pages over several screens. Colours stay
# with the theme; only spacing and sizes change. Scoped to the main area so the sidebar keeps its own tuned layout.
COMPACT_CSS = """
<style>
    /* Page rhythm: ONE vertical gap between elements; headings/paragraphs/cards add no hidden extra spacing. */
    /* Streamlit's fixed header bar is 3.75rem tall: the page must start below it or the banner is cut off. */
    [data-testid="stMainBlockContainer"] { padding-top: 3.1rem !important; padding-bottom: 2rem !important; }
    [data-testid="stMainBlockContainer"] [data-testid="stVerticalBlock"]   { gap: 0.7rem !important; }
    [data-testid="stMainBlockContainer"] [data-testid="stHorizontalBlock"] { gap: 0.75rem !important; }

    /* Streamlit gives every markdown block margin-bottom:-1rem to cancel the last paragraph's 1rem margin. That only
       works for plain paragraphs: HTML cards (<div>) then spill 1rem past their box and the next element overlaps
       them. Cancel the trick and zero the last child's margin instead - same result for text, correct for cards. */
    [data-testid="stMainBlockContainer"] [data-testid="stMarkdownContainer"] { margin-bottom: 0 !important; }
    [data-testid="stMainBlockContainer"] [data-testid="stMarkdownContainer"] > *:last-child { margin-bottom: 0 !important; }
    [data-testid="stMainBlockContainer"] [data-testid="stMarkdownContainer"] p { margin: 0 0 0.5rem 0 !important; }

    /* headings */
    [data-testid="stMainBlockContainer"] h1 { font-size: 1.75rem !important; line-height: 1.2  !important; padding: 0.1rem 0 0.3rem  !important; }
    [data-testid="stMainBlockContainer"] h2 { font-size: 1.4rem  !important; line-height: 1.25 !important; padding: 0.1rem 0 0.25rem !important; }
    [data-testid="stMainBlockContainer"] h3 { font-size: 1.12rem !important; line-height: 1.3  !important; padding: 0.1rem 0 0.2rem  !important; }
    [data-testid="stMainBlockContainer"] h4 { font-size: 1rem    !important; line-height: 1.3  !important; padding: 0.1rem 0 0.15rem !important; }
    [data-testid="stMainBlockContainer"] hr { margin: 0.5rem 0 !important; }

    /* inputs, tabs, metrics, expanders, buttons, alerts */
    [data-testid="stMainBlockContainer"] [data-testid="stWidgetLabel"] { margin-bottom: 0.15rem !important; }
    [data-testid="stMainBlockContainer"] [data-baseweb="tab-panel"]   { padding-top: 0.6rem !important; }
    [data-testid="stMainBlockContainer"] div[data-testid="stMetric"]  { padding: 0.6rem 0.95rem !important; }
    [data-testid="stMainBlockContainer"] div[data-testid="stMetricValue"] { font-size: 1.55rem !important; }
    [data-testid="stMainBlockContainer"] [data-testid="stExpander"] summary { padding: 0.45rem 0.85rem !important; }
    [data-testid="stMainBlockContainer"] [data-testid="stExpanderDetails"]  { padding: 0.55rem 0.85rem 0.75rem !important; }
    [data-testid="stMainBlockContainer"] .stButton > button,
    [data-testid="stMainBlockContainer"] .stDownloadButton > button,
    [data-testid="stMainBlockContainer"] .stLinkButton a { min-height: 2.2rem !important; padding: 0.25rem 0.8rem !important; }
    [data-testid="stMainBlockContainer"] [data-testid="stAlert"] { padding: 0.55rem 0.85rem !important; }
</style>
"""


def get_theme_css(dark_mode: bool) -> str:
    return (DARK_CSS if dark_mode else LIGHT_CSS) + COMPACT_CSS
