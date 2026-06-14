"""
LLM backend for JobPilot.

Environment detection:
  - Deployed (Render, etc.): RENDER env var is set automatically by Render.
    Must have a cloud LLM key (Claude / Gemini / OpenAI). Ollama is never used.
  - Local dev: no RENDER var. Cloud keys are used if present, otherwise
    falls back to Ollama at localhost:11434.

Cloud provider priority (first key found wins):
  1. Anthropic Claude  — ANTHROPIC_API_KEY
  2. Google Gemini     — GOOGLE_API_KEY
  3. OpenAI            — OPENAI_API_KEY
"""
import json
import logging
import os
import re

logger = logging.getLogger(__name__)

# Module-level client singletons — avoid re-instantiating on every call
_anthropic_client = None
_openai_client = None


_BANNED_PHRASES = """Do NOT use these words or phrases under any circumstances:
leverage, leveraging, passionate, dynamic, synergy, synergize, spearheaded, seamlessly,
robust, proactive, results-driven, detail-oriented, go-getter, thought leader,
paradigm shift, fast-paced environment, innovative solutions, game-changing, transformative,
cutting-edge, best-in-class, world-class, hit the ground running, move the needle,
circle back, take ownership, deliverables, impactful, actionable."""

_VOICE_RULES = """Writing style requirements:
- Match the natural vocabulary and tone shown in the original resume
- Vary sentence length deliberately — mix short punchy sentences (under 10 words) with longer explanatory ones (20-30 words)
- Write as if a thoughtful person typed this in one sitting, not assembled from a template
- Specific numbers and named technologies always beat vague claims
- If you cannot be specific, be brief rather than padded"""


# ── Environment & provider detection ─────────────────────────────────────────

def is_deployed() -> bool:
    """True when running on a hosted server (Render, Streamlit Cloud, etc.)."""
    return bool(
        os.getenv("RENDER")                       # Render sets this automatically
        or os.getenv("STREAMLIT_SHARING_MODE")    # Streamlit Community Cloud
        or os.getenv("ENVIRONMENT") == "production"  # generic override
    )


def get_provider() -> str:
    """Return the active LLM provider string."""
    if os.getenv("ANTHROPIC_API_KEY"):
        return "claude"
    if os.getenv("GOOGLE_API_KEY"):
        return "gemini"
    if os.getenv("OPENAI_API_KEY"):
        return "openai"
    # Only allow Ollama in local dev
    if not is_deployed():
        return "ollama"
    # Deployed with no key — caller must handle this
    return "none"


def get_provider_label() -> str:
    labels = {
        "claude": "Claude Sonnet 4.6",
        "gemini": "Gemini 1.5 Flash",
        "openai": "GPT-4o-mini",
        "ollama": "Ollama llama3.1 (local)",
        "none": "⚠️ No LLM configured",
    }
    return labels.get(get_provider(), "Unknown")


# ── Chat dispatch ─────────────────────────────────────────────────────────────

def _chat(prompt: str, max_tokens: int = 800) -> str:
    provider = get_provider()

    if provider == "none":
        raise RuntimeError(
            "No LLM API key is configured. "
            "Set ANTHROPIC_API_KEY, GOOGLE_API_KEY, or OPENAI_API_KEY "
            "in your Render environment variables."
        )
    if provider == "claude":
        return _chat_claude(prompt, max_tokens)
    if provider == "gemini":
        return _chat_gemini(prompt, max_tokens)
    if provider == "openai":
        return _chat_openai(prompt, max_tokens)
    return _chat_ollama(prompt, max_tokens)


def _get_anthropic_client():
    global _anthropic_client
    if _anthropic_client is None:
        import anthropic
        _anthropic_client = anthropic.Anthropic(api_key=os.getenv("ANTHROPIC_API_KEY"))
    return _anthropic_client


def _get_openai_client(base_url: str = None, api_key: str = None):
    global _openai_client
    if base_url is not None:
        from openai import OpenAI
        return OpenAI(api_key=api_key or "ollama", base_url=base_url)
    if _openai_client is None:
        from openai import OpenAI
        _openai_client = OpenAI(api_key=os.getenv("OPENAI_API_KEY"))
    return _openai_client


def _chat_claude(prompt: str, max_tokens: int) -> str:
    model = os.getenv("CLAUDE_MODEL", "claude-sonnet-4-6")
    client = _get_anthropic_client()
    msg = client.messages.create(
        model=model,
        max_tokens=max_tokens,
        messages=[{"role": "user", "content": prompt}],
    )
    return msg.content[0].text.strip()


def _chat_gemini(prompt: str, max_tokens: int) -> str:
    import google.generativeai as genai
    genai.configure(api_key=os.getenv("GOOGLE_API_KEY"))
    model = genai.GenerativeModel("gemini-1.5-flash")
    resp = model.generate_content(
        prompt,
        generation_config={"max_output_tokens": max_tokens},
    )
    return resp.text.strip()


def _chat_openai(prompt: str, max_tokens: int) -> str:
    client = _get_openai_client()
    msg = client.chat.completions.create(
        model="gpt-4o-mini",
        max_tokens=max_tokens,
        messages=[{"role": "user", "content": prompt}],
    )
    return msg.choices[0].message.content.strip()


def _chat_ollama(prompt: str, max_tokens: int) -> str:
    client = _get_openai_client(base_url="http://localhost:11434/v1", api_key="ollama")
    msg = client.chat.completions.create(
        model="llama3.1",
        max_tokens=max_tokens,
        messages=[{"role": "user", "content": prompt}],
    )
    return msg.choices[0].message.content.strip()


def _clean_json(raw: str) -> str:
    return re.sub(r"^```json\s*|^```\s*|\s*```$", "", raw, flags=re.MULTILINE).strip()


# ── Public functions ──────────────────────────────────────────────────────────

def analyze_match(resume_text: str, job: dict) -> dict:
    prompt = f"""You are a recruiter screening applications. Evaluate this resume against the job posting.

RESUME:
{resume_text[:4000]}

JOB TITLE: {job['title']}
COMPANY: {job['company']}
DESCRIPTION:
{job['description'][:3000]}

Respond ONLY with raw JSON — no markdown fences, no preamble, no explanation after:
{{
  "match_score": <integer 0-100>,
  "matching_skills": ["skill1", "skill2"],
  "missing_skills": ["skill1", "skill2"],
  "strengths": ["brief point 1", "brief point 2"],
  "gaps": ["brief gap 1"],
  "summary": "<2 honest sentences, no fluff>"
}}"""

    try:
        raw = _clean_json(_chat(prompt, max_tokens=1200))
        return json.loads(raw)
    except Exception as e:
        logger.error("analyze_match failed: %s", e)
        return {
            "match_score": 0,
            "matching_skills": [],
            "missing_skills": [],
            "strengths": [],
            "gaps": [],
            "summary": "Analysis failed. Please retry.",
        }


def tailor_resume(resume_text: str, job: dict) -> str:
    prompt = f"""You are a professional resume editor. Your job is to ALIGN and POLISH — never to invent.

The candidate is the sole source of truth. Every fact, number, company name, job title, technology, date, and achievement in your output MUST already exist verbatim or clearly implied in the ORIGINAL RESUME below. If it is not there, leave it out.

═══════════════════════════════════════
ORIGINAL RESUME (source of truth)
═══════════════════════════════════════
{resume_text[:5000]}

═══════════════════════════════════════
TARGET ROLE
═══════════════════════════════════════
{job['title']} at {job['company']}

JOB DESCRIPTION:
{job['description'][:3000]}

═══════════════════════════════════════
YOUR TASK — what AI does (and does NOT do)
═══════════════════════════════════════
YOU MAY:
✓ Reorder bullets within a role to lead with the most relevant ones for this job
✓ Tighten verbose sentences while keeping all the original facts intact
✓ Weave in keywords from the job description naturally — but only when they describe something the candidate already did
✓ Rewrite the professional summary to speak directly to this role, using only skills/experience already present in the resume
✓ De-emphasise or move to the bottom bullets that are irrelevant to this role
✓ Standardise formatting and section order

YOU MUST NOT:
✗ Invent any metric, percentage, dollar amount, or outcome not in the original resume
✗ Add any technology, tool, language, or framework the candidate did not list
✗ Add any responsibility, project, or achievement that does not exist in the original
✗ Change any company name, job title, date, or degree
✗ Use vague filler bullets like "drove growth through strategic initiatives" — if you can't ground it in the original, omit it
✗ Pad the resume to look more impressive — a shorter honest resume beats a longer fabricated one

INTEGRITY CHECK: Before writing each bullet, ask yourself: "Is every word in this bullet supported by the original resume?" If no → rewrite or cut.

{_BANNED_PHRASES}

{_VOICE_RULES}

STRUCTURE:
1. Name / Contact (unchanged)
2. Professional Summary — 3-4 sentences targeting this role, built only from what is in the resume
3. Experience — same roles and dates as original; reordered/tightened bullets only
4. Skills — same skills as original; reorder to match job description priority
5. Education — unchanged

Output the complete tailored resume text only. No preamble, no commentary after."""

    return _chat(prompt, max_tokens=4000)


def generate_cover_letter(resume_text: str, job: dict, candidate_name: str = "Candidate") -> str:
    company = job.get("company", "the company")
    prompt = f"""You are a cover letter editor, not a ghostwriter. Your job is to help the candidate tell their real story clearly — not to invent a story for them.

Every experience, achievement, and number you mention MUST come from the RESUME below. You are building a narrative from real facts, not creating facts to fill a narrative.

═══════════════════════════════════════
CANDIDATE RESUME (your only source of facts)
═══════════════════════════════════════
{resume_text[:3000]}

═══════════════════════════════════════
ROLE
═══════════════════════════════════════
{candidate_name} is applying for: {job['title']} at {company}

JOB DESCRIPTION:
{job['description'][:2500]}

═══════════════════════════════════════
RULES
═══════════════════════════════════════
FACTS — you must not invent:
✗ No metric or number unless it is in the resume
✗ No technology or tool unless the candidate listed it
✗ No project, achievement, or outcome unless it is in the resume
✗ No claim about culture fit, passion, or personal qualities that isn't grounded in a real example from the resume

STRUCTURE — what you are building:
Paragraph 1 — Opening hook (2-3 sentences)
  • DO NOT start with "I am writing to", "I am excited to", "I am reaching out"
  • Open with one specific, real achievement from the resume — the kind of thing only this candidate could have written
  • Then connect it directly to what this role requires

Paragraph 2 — Relevant experience (3-5 sentences)
  • Pick the 2-3 experiences from the resume most relevant to this job description
  • Use real details: actual numbers, actual technologies, actual outcomes from the resume
  • If no number is available, describe what happened concretely — avoid vague verbs

Paragraph 3 — Why this company (2-3 sentences)
  • One specific, honest reason to work at {company} — based only on what the job description reveals about the company, team, or product
  • It must be specific enough that it could NOT be copy-pasted to a competitor

Paragraph 4 — Close (2 sentences max)
  • Direct and confident. No gushing. A simple call to action.

{_BANNED_PHRASES}

{_VOICE_RULES}

Length: under 380 words. Tone: the way a competent professional speaks — not performing enthusiasm, just clear and direct.

Output only the body text. No "Dear Hiring Manager", no date, no subject line, no sign-off name — just the four paragraphs."""

    return _chat(prompt, max_tokens=1200)


def suggest_job_searches(resume_text: str) -> dict:
    prompt = f"""You are a career counselor analyzing a resume to recommend job searches.

RESUME:
{resume_text[:4000]}

Based on the skills, experience level, job history, and career trajectory visible in this resume, suggest the most effective job searches this person should run.

Consider:
- What roles this person is clearly qualified for RIGHT NOW (not stretch goals)
- Alternative job titles that map to the same skills (companies use different titles for the same work)
- Whether this person is a better fit for remote, onsite, or hybrid based on their listed experience
- 3-5 concrete search queries, not generic categories

Respond ONLY with raw JSON — no markdown, no preamble:
{{
  "primary_titles": ["<most obvious job title 1>", "<title 2>"],
  "alternative_titles": ["<less obvious but valid title 1>", "<title 2>"],
  "experience_level": "<junior|mid-level|senior|staff|executive>",
  "suggested_searches": [
    {{
      "keywords": "<search keywords to enter in a job board>",
      "location_type": "<remote|onsite|hybrid|any>",
      "rationale": "<one sentence: why this search fits this resume>"
    }}
  ]
}}"""

    try:
        raw = _clean_json(_chat(prompt, max_tokens=1000))
        return json.loads(raw)
    except Exception as e:
        logger.error("suggest_job_searches failed: %s", e)
        return {
            "primary_titles": [],
            "alternative_titles": [],
            "experience_level": "unknown",
            "suggested_searches": [],
        }


def generate_manual_actions(
    resume_text: str,
    job: dict,
    tailored_resume: str,
    cover_letter: str,
) -> list:
    company = job.get("company", "the company")
    prompt = f"""You are a senior career coach doing a final integrity review before this application is submitted.

Your primary job is to catch anything the AI may have invented or embellished. The ORIGINAL RESUME is the ground truth — anything in the tailored documents that cannot be traced back to it is a problem.

═══════════════════════════════════════
ORIGINAL RESUME (ground truth)
═══════════════════════════════════════
{resume_text[:3000]}

JOB: {job['title']} at {company}

═══════════════════════════════════════
AI-GENERATED TAILORED RESUME (needs human review)
═══════════════════════════════════════
{tailored_resume[:4000]}

═══════════════════════════════════════
AI-GENERATED COVER LETTER (needs human review)
═══════════════════════════════════════
{cover_letter[:2000]}

═══════════════════════════════════════
WHAT TO CHECK
═══════════════════════════════════════
1. INVENTED CONTENT — the most critical check
   • Any metric, percentage, or dollar amount in the tailored docs that is NOT in the original resume → flag it with the exact text
   • Any technology, tool, or skill claimed that the original resume does not list → flag it
   • Any responsibility or achievement that cannot be found in any form in the original resume → flag it
   • Quote the exact invented phrase so the candidate knows what to fix or delete

2. VERIFICATION — softer factual drift
   • Job titles, company names, or dates that changed slightly
   • Degrees or certifications worded differently than the original

3. PERSONALIZATION — cover letter specificity
   • Any sentence referencing {company} that could copy-paste to any other company → flag the exact sentence
   • The opening should reference a real achievement; if it's vague, flag it

4. AUTHENTICITY — AI fingerprints
   • Phrases like "results-driven", "passionate about", "I am confident that", "I would be a great fit", "proven track record", "strong work ethic" — flag the exact phrase
   • Bullets that are vague process statements ("managed end-to-end delivery") with no real detail — flag them

5. MISSING STRENGTHS — things the candidate has that didn't make it in
   • Relevant skills, certifications, or achievements in the original that match the job description but are absent from the tailored resume

6. FORMATTING — structural issues
   • Placeholder text like [Company Name], [Date], [Your Name]
   • Broken bullet structure, doubled spaces, or obvious template artifacts

Return 3-8 action items, prioritising HIGH. Respond ONLY with a raw JSON array — no markdown, no preamble:
[
  {{
    "priority": "<high|medium|low>",
    "category": "<invented|verification|personalization|authenticity|missing|formatting>",
    "action": "<specific action — quote the exact text that needs fixing>",
    "reason": "<one sentence on why this matters to a recruiter>"
  }}
]"""

    try:
        raw = _clean_json(_chat(prompt, max_tokens=1500))
        result = json.loads(raw)
        return result if isinstance(result, list) else []
    except Exception as e:
        logger.error("generate_manual_actions failed: %s", e)
        return []
