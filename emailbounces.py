import pandas as pd
import re
from datetime import timedelta

INPUT_CSV = "input_emails.csv"
OUTPUT_CSV = "bounces_found.csv"

PARTNERS_SENDER = "partners@blackbird.xyz"

# --- Regexes ---
EMAIL_RE = re.compile(r"[A-Z0-9._%+-]+@[A-Z0-9.-]+\.[A-Z]{2,}", re.I)

BOUNCE_FROM_MARKERS = [
    "mailer-daemon",
    "postmaster",
    "mail delivery subsystem",
    "bounce",
    "bounces",
]

BOUNCE_SUBJECT_MARKERS = [
    "delivery status notification",
    "undelivered mail returned to sender",
    "returned mail",
    "delivery failure",
    "delivery has failed",
    "message not delivered",
    "address not found",
]

# --- Helpers ---
def normalize(s: str) -> str:
    return (s or "").strip().lower()

def extract_emails(text: str) -> list[str]:
    if not isinstance(text, str):
        return []
    return sorted(set([e.lower() for e in EMAIL_RE.findall(text)]))

def looks_like_bounce(from_addr: str, subject: str, content: str) -> bool:
    f = normalize(from_addr)
    s = normalize(subject)
    c = normalize(content)

    # Exclude common non-bounce auto replies
    if any(x in s for x in ["out of office", "automatic reply", "autoreply"]):
        return False

    if any(m in f for m in BOUNCE_FROM_MARKERS):
        return True
    if any(m in s for m in BOUNCE_SUBJECT_MARKERS):
        return True

    # Fallback: DSN-ish body signals
    dsn_markers = [
        "your message wasn't delivered",
        "delivery has failed",
        "diagnostic-code",
        "final-recipient",
        "original-recipient",
        "status:",
        "dns error",
        "mailbox unavailable",
    ]
    return any(m in c for m in dsn_markers)

def bucket_reason(content: str) -> str:
    c = normalize(content)

    # Domain / DNS issues
    if "domain" in c and ("couldn't be found" in c or "dns error" in c or "null mx" in c):
        return "DOMAIN/DNS (bad domain / no MX)"
    if "returned null mx" in c or "rfc7505" in c:
        return "DOMAIN/DNS (Null MX / no email)"

    # User / mailbox issues
    if any(x in c for x in ["address not found", "user unknown", "no such user", "5.1.1"]):
        return "BAD ADDRESS (user not found)"
    if any(x in c for x in ["mailbox full", "quota exceeded", "over quota", "5.2.2"]):
        return "MAILBOX FULL / OVER QUOTA"

    # Blocking / policy
    if any(x in c for x in ["blocked", "spam", "policy", "reputation", "5.7.1"]):
        return "BLOCKED / POLICY (spam/reputation)"

    # Temporary deferrals
    if any(x in c for x in ["temporarily", "try again later", "4.", "rate limit", "greylist"]):
        return "TEMPORARY (retry later)"

    return "OTHER/UNKNOWN"

def parse_date_series(df: pd.DataFrame) -> pd.DataFrame:
    # Your sample date format is MM/DD/YYYY
    df["date_parsed"] = pd.to_datetime(df["date"], errors="coerce", format="%m/%d/%Y")
    # If some rows include time, this will still parse; if not, it's midnight.
    return df

def find_original_sent(df_sent: pd.DataFrame, bounced_email: str, bounce_date: pd.Timestamp) -> dict:
    """
    Try to find the most likely outgoing message from partners@blackbird.xyz
    that included bounced_email in To or CC, within a lookback window.
    """
    if pd.isna(bounce_date):
        lookback_start = None
        lookback_end = None
    else:
        lookback_start = bounce_date - timedelta(days=30)
        lookback_end = bounce_date + timedelta(days=1)

    candidates = df_sent.copy()

    if lookback_start is not None:
        candidates = candidates[(candidates["date_parsed"] >= lookback_start) & (candidates["date_parsed"] <= lookback_end)]

    # Candidate if bounced_email appears anywhere in to/cc
    be = bounced_email.lower()
    mask = (
        candidates["to_emails"].apply(lambda xs: be in xs) |
        candidates["cc_emails"].apply(lambda xs: be in xs)
    )
    candidates = candidates[mask]

    if candidates.empty:
        return {
            "orig_sent_date": "",
            "orig_subject": "",
            "orig_to": "",
            "orig_cc": "",
        }

    # Pick the closest prior send (prefer <= bounce_date if possible)
    if not pd.isna(bounce_date):
        candidates["delta_days"] = (bounce_date - candidates["date_parsed"]).abs()
        # Prefer those sent before bounce
        candidates["sent_before_bounce"] = candidates["date_parsed"] <= bounce_date
        candidates = candidates.sort_values(by=["sent_before_bounce", "delta_days"], ascending=[False, True])
    else:
        candidates = candidates.sort_values(by=["date_parsed"], ascending=False)

    top = candidates.iloc[0]
    return {
        "orig_sent_date": top.get("date", "") or "",
        "orig_subject": top.get("subject", "") or "",
        "orig_to": top.get("to", "") or "",
        "orig_cc": top.get("cc", "") or "",
    }

def main():
    df = pd.read_csv(INPUT_CSV, dtype=str, keep_default_na=False)
    df = parse_date_series(df)

    # Precompute email lists from To/CC (robust to commas / "and" / weird separators)
    df["to_emails"] = df["to"].apply(extract_emails)
    df["cc_emails"] = df["cc"].apply(extract_emails)

    # Split sent vs received for matching
    df_sent = df[df["from"].apply(normalize) == PARTNERS_SENDER].copy()

    # Identify bounce rows
    df["is_bounce"] = df.apply(lambda r: looks_like_bounce(r.get("from",""), r.get("subject",""), r.get("content","")), axis=1)
    df_bounce = df[df["is_bounce"]].copy()

    rows = []
    for _, r in df_bounce.iterrows():
        bounce_from = r.get("from", "")
        bounce_subject = r.get("subject", "")
        bounce_date = r.get("date_parsed", pd.NaT)
        content = r.get("content", "")

        # Extract candidate bounced emails from content
        content_emails = extract_emails(content)

        # Heuristic: the bounced recipient is usually NOT your own domains.
        bounced_candidates = [e for e in content_emails if not e.endswith("@blackbird.xyz")]

        if not bounced_candidates:
            # Still record the bounce row, even if we can't parse recipient
            bounced_candidates = [""]

        reason = bucket_reason(content)

        for bounced_email in bounced_candidates:
            orig = find_original_sent(df_sent, bounced_email, bounce_date) if bounced_email else {
                "orig_sent_date": "",
                "orig_subject": "",
                "orig_to": "",
                "orig_cc": "",
            }

            rows.append({
                "bounce_date": r.get("date", ""),
                "bounce_from": bounce_from,
                "bounce_subject": bounce_subject,
                "bounced_recipient_email": bounced_email,
                "reason_bucket": reason,
                "orig_sent_date": orig["orig_sent_date"],
                "orig_subject": orig["orig_subject"],
                "orig_to": orig["orig_to"],
                "orig_cc": orig["orig_cc"],
            })

    out = pd.DataFrame(rows).drop_duplicates()
    out.to_csv(OUTPUT_CSV, index=False)
    print(f"Done. Found {len(out)} bounced-recipient rows. Wrote {OUTPUT_CSV}")

if __name__ == "__main__":
    main()
