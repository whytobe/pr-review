"""Check the Go subscription and model metadata without transmitting any PR content."""

from .transport import ReviewError, send

ROOT = "https://opencode.ai/inference/go"
AGENT = "whytobe-pr-review/1.0 (GitHub pull request review)"


def confirm_go(model, key, session):
    if not key:
        raise ReviewError("Missing central AI configuration")
    headers = {"User-Agent": AGENT, "x-opencode-session": session}
    try:
        catalog = send("GET", ROOT + "/v1/models", headers)
        matches = [item for item in catalog["data"] if item["id"] == model]
        if len(matches) != 1:
            raise ReviewError("Selected model missing or ambiguous in the Go catalog")
        policy = matches[0]["go"]
        if policy.get("training") is not False:
            raise ReviewError("Go could not confirm the no-training policy")
        if model.lower().startswith("deepseek-") and policy.get("zdr") is not True:
            raise ReviewError("Go could not confirm zero data retention for DeepSeek")
        usage = send("GET", ROOT + "/v1/usage", {**headers, "Authorization": "Bearer " + key})[
            "usage"
        ]
        for window in ("rolling", "weekly", "monthly"):
            if usage[window]["status"] != "ok":
                raise ReviewError(f"Go {window} allowance unavailable")
    except (TypeError, KeyError, AttributeError) as exc:
        raise ReviewError("Go allowance or privacy metadata missing") from exc
