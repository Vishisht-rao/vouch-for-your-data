"""
Qualtrics Dataset Generator.

Turns the survey responses collected for one Survey ID into a signed dataset plus
its receipt. Send Code emails a one-time code to the survey's owner, the Reply-To in
its Qualtrics workflow. Entering the code collects any of that survey's response emails
still waiting in the logging inbox, signs the dataset again if anything changed, and
offers the two files (see pipeline.py). On the server a timer also collects every few
minutes, because Qualtrics only keeps each response's report link working for a while.
Verification lives in a separate app, verify_ui.py at the repo root, because generating
needs the PRIVATE signing key and the Gmail login, while checking needs only a public key.

Two ways this runs:
  • Locally: an expired Gmail login opens a browser to log in again.
  • Hosted (PROVENANCE_HOSTED=1): there is no browser, so an expired login is reported
    instead, and whatever was collected before is still signed and served.

Run it from survey_witness/:  python generate_ui.py   ->  http://localhost:8056
"""

from dash import Dash, html, dcc, Input, Output, State
import dash_bootstrap_components as dbc
import json
import os
import sys

import pipeline

app = Dash(
    __name__,
    external_stylesheets=[dbc.themes.BOOTSTRAP],
    suppress_callback_exceptions=True,
)
server = app.server   # WSGI entry point for production (gunicorn generate_ui:server)
app.title = "Qualtrics Dataset Generator"

VERIFY_BLUE = "#5e89e6"

# Where the tutorial link points. Override with PROVENANCE_TUTORIAL_URL.
TUTORIAL_URL = os.environ.get("PROVENANCE_TUTORIAL_URL", "https://tutorial.data-provenance.net")
# Where to send someone who wants to CHECK a dataset rather than make one.
VERIFY_URL = os.environ.get("PROVENANCE_VERIFY_URL", "https://verify.data-provenance.net")


BUTTON_STYLE = {"backgroundColor": VERIFY_BLUE, "borderColor": VERIFY_BLUE, "color": "white"}
HIDDEN, SHOWN = {"display": "none"}, {"display": "block"}

app.layout = dbc.Container(
    [
        dcc.Download(id="download-canonical"),
        dcc.Download(id="download-receipt"),
        # The access grant handed out once the right code is entered. Downloads are only
        # served with a grant for that Survey ID, checked on the server.
        dcc.Store(id="access-grant"),

        html.H1(
            "Qualtrics Dataset Generator",
            className="text-center my-4",
            style={"fontSize": "44px", "fontWeight": "bold"},
        ),
        html.P(
            [
                html.A("Open the tutorial ↗", href=TUTORIAL_URL.rstrip("/") + "/?p=researcher.qualtrics", target="_blank",
                       style={"textDecoration": "none"}),
                html.Span("  ·  ", style={"color": "#aaa"}),
                html.A("Verify a dataset ↗", href=VERIFY_URL, target="_blank",
                       style={"textDecoration": "none"}),
            ],
            className="text-center mb-4",
        ),

        html.Br(),
        html.H3("Get Your Signed Dataset", className="text-center"),
        html.P(
            "Enter your Survey ID and we'll email a code to the address set as the Reply-To in "
            "your survey's Qualtrics workflow. Enter that code here to download your signed "
            "dataset. The Survey ID begins with SV_ and appears in the URL whenever any page of "
            "your survey is open.",
            className="text-center text-muted",
            style={"maxWidth": "760px", "margin": "0 auto 24px"},
        ),

        dbc.Input(id="survey-id-input", placeholder="Enter Qualtrics Survey ID",
                  type="text", size="lg"),
        html.Br(),
        html.Div(dbc.Button("Send Code", id="send-code-button", size="lg", style=BUTTON_STYLE),
                 className="text-center"),
        html.Br(),
        dcc.Loading(html.Div(id="code-sent-result"), type="circle"),

        html.Div(
            [
                dbc.Input(id="code-input", placeholder="Enter the 6 digit code from the email",
                          type="text", size="lg", inputMode="numeric", autoComplete="one-time-code",
                          maxLength=6),
                html.Br(),
                html.Div(dbc.Button("Verify Code", id="verify-code-button", size="lg",
                                    style=BUTTON_STYLE),
                         className="text-center"),
                html.Br(),
            ],
            id="code-section", style=HIDDEN,
        ),

        dcc.Loading(html.Div(id="generation-result"), type="circle"),
        html.Br(),

        html.Div(
            [
                dbc.Button("Download Dataset", id="download-canonical-button",
                           color="success", className="me-2"),
                dbc.Button("Download Receipt", id="download-receipt-button",
                           color="primary"),
            ],
            id="download-buttons", className="text-center", style=HIDDEN,
        ),

        html.Hr(className="mt-5"),
        html.P(
            [
                "The dataset and its receipt go together, and you need both to verify it. "
                "To check a dataset you already have, use the ",
                html.A("verification tool", href=VERIFY_URL, target="_blank"),
                ".",
            ],
            className="text-center text-muted", style={"fontSize": "15px"},
        ),
    ],
    fluid=True,
    style={"paddingTop": "40px", "maxWidth": "1000px", "paddingBottom": "60px"},
)


HOSTED = bool(os.environ.get("PROVENANCE_HOSTED"))


def _log(*a):
    print(*a, file=sys.stderr)


def _plural(n, word):
    return f"{n} {word}{'' if n == 1 else 's'}"


def _alert(msg, color="warning", notes=()):
    return dbc.Alert([html.P(msg, className="mb-0"),
                      *[html.P(n, className="mb-0 mt-2") for n in notes]], color=color)


def _survey_id_problem(survey_id):
    if not survey_id:
        return "Please enter a survey ID."
    if not pipeline.valid_survey_id(survey_id):
        return (f"{survey_id} doesn't look like a Survey ID. A Survey ID starts with SV_, "
                "like SV_4Zx4XItBfyL33jo.")
    return None


@app.callback(
    Output("code-sent-result", "children", allow_duplicate=True),
    Output("code-section", "style", allow_duplicate=True),
    Output("generation-result", "children", allow_duplicate=True),
    Output("download-buttons", "style", allow_duplicate=True),
    Output("access-grant", "data", allow_duplicate=True),
    Input("survey-id-input", "value"),
    prevent_initial_call=True,
)
def survey_id_changed(_):
    # A code and the downloads belong to one survey, so typing a different ID starts over.
    return None, HIDDEN, None, HIDDEN, None


@app.callback(
    Output("code-sent-result", "children"),
    Output("code-section", "style"),
    Input("send-code-button", "n_clicks"),
    State("survey-id-input", "value"),
    prevent_initial_call=True,
)
def send_code(n_clicks, survey_id):
    survey_id = (survey_id or "").strip()
    problem = _survey_id_problem(survey_id)
    if problem:
        return _alert(problem), HIDDEN

    status, info = pipeline.request_code(survey_id, interactive=not HOSTED, log=_log)
    if status == "sent":
        return _alert(f"We sent a 6 digit code to {info}. Enter it below. It works for "
                      f"{pipeline.CODE_TTL // 60} minutes. If it hasn't arrived in a minute or "
                      "two, check your spam folder.", color="info"), SHOWN
    if status == "wait":
        return _alert(f"A code was sent less than a minute ago, so check your inbox for it. You "
                      f"can ask for another one in {_plural(info, 'second')}."), SHOWN
    if status == "too_many":
        return _alert("Too many codes have been asked for this survey in the last hour. "
                      "Try again later."), HIDDEN
    if status == "no_responses":
        return _alert(f"There are no responses for {survey_id} yet. Check the Survey ID is "
                      "right. If it is, try again once your survey has its first response."), HIDDEN
    if status == "no_email":
        return _alert(f"{survey_id} doesn't have an email address to send a code to. Add your "
                      "email as the Reply-To in your survey's Qualtrics workflow, submit a "
                      "response, and try again."), HIDDEN
    _log(f"[send code] {survey_id}: {info}")
    return _alert("A code can't be sent right now. Try again later."), HIDDEN


@app.callback(
    Output("generation-result", "children"),
    Output("download-buttons", "style"),
    Output("access-grant", "data"),
    Input("verify-code-button", "n_clicks"),
    State("survey-id-input", "value"),
    State("code-input", "value"),
    prevent_initial_call=True,
)
def verify_code(n_clicks, survey_id, code):
    survey_id = (survey_id or "").strip()
    problem = _survey_id_problem(survey_id)
    if problem:
        return _alert(problem), HIDDEN, None
    status, info = pipeline.check_code(survey_id, code)
    if status == "wrong":
        tries = f"{info} more {'try' if info == 1 else 'tries'}"
        return _alert(f"That code isn't right. You have {tries} before you need a new code."),\
            HIDDEN, None
    if status == "locked":
        return _alert("That code has been tried too many times. Ask for a new one with "
                      "Send Code."), HIDDEN, None
    if status == "expired":
        return _alert("That code has expired or was already used. Ask for a new one with "
                      "Send Code."), HIDDEN, None
    grant = info

    ready, summary, inbox_error = pipeline.refresh_dataset(
        survey_id, interactive=not HOSTED, log=_log)
    if inbox_error:
        # The details are for whoever runs the server, so they go to its log.
        _log(f"[generate] {survey_id}: {inbox_error}")

    notes = []
    expired = len([1 for sid, _ in (summary or {}).get("expired", []) if sid == survey_id])
    if expired:
        notes.append(f"{_plural(expired, 'response')} couldn't be added because Qualtrics no "
                     "longer shows their details. That happens when a response is collected "
                     "long after it was submitted.")

    if not ready:
        msg = (f"There's no signed dataset for {survey_id} yet. Check the Survey ID is right. "
               "If it is, try again later.")
        if inbox_error:
            msg = (f"There's no signed dataset for {survey_id} yet, and new responses can't be "
                   "checked for right now. Try again later.")
        return _alert(msg, notes=notes), HIDDEN, None

    try:
        with open(pipeline.path_for(survey_id, "receipt.json")) as f:
            rows = json.load(f).get("row_count")
    except (OSError, ValueError):
        rows = None
    msg = f"The signed dataset for {survey_id} is ready"
    msg += f" with {_plural(rows, 'response')}." if isinstance(rows, int) else "."
    msg += " Use the two buttons below to download it."
    if inbox_error:
        notes.append("New responses can't be checked for right now, so this may be missing "
                     "the most recent ones. Try again later to get them.")
    return _alert(msg, color="warning" if notes else "info", notes=notes), SHOWN, grant


def _send(survey_id, suffix, grant):
    """Serve one of the two files, only to someone holding a grant for this survey. The
    grant is checked here, on the server, so calling this callback directly with just a
    Survey ID gets nothing."""
    survey_id = (survey_id or "").strip()
    if not pipeline.valid_survey_id(survey_id) or not pipeline.grant_ok(grant, survey_id):
        return None
    path = pipeline.path_for(survey_id, suffix)
    if not os.path.exists(path):
        return None
    # On disk the dataset is <sid>_canonical.jsonl, the name the signing scripts use, but
    # the person downloading it just sees it as their dataset.
    return dcc.send_file(path, filename=f"{survey_id}_{suffix.replace('canonical', 'dataset')}")


@app.callback(
    Output("download-canonical", "data"),
    Input("download-canonical-button", "n_clicks"),
    State("survey-id-input", "value"),
    State("access-grant", "data"),
    prevent_initial_call=True,
)
def download_dataset(n_clicks, survey_id, grant):
    return _send(survey_id, "canonical.jsonl", grant)


@app.callback(
    Output("download-receipt", "data"),
    Input("download-receipt-button", "n_clicks"),
    State("survey-id-input", "value"),
    State("access-grant", "data"),
    prevent_initial_call=True,
)
def download_receipt_file(n_clicks, survey_id, grant):
    return _send(survey_id, "receipt.json", grant)


if __name__ == "__main__":
    app.run(debug=True, port=8056)
