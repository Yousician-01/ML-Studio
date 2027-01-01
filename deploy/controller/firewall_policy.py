"""Shared standard-library-only public firewall semantics."""

import json
import re


def _owner(owner):
    if not isinstance(owner, str) or not re.fullmatch("[0-9a-f]{12}", owner):
        raise ValueError("Invalid public runtime owner")
    return owner


def bridge_name(owner, slot):
    _owner(owner)
    if type(slot) is not int or not 0 <= slot < 8:
        raise ValueError("Invalid public runtime slot")
    return f"mp{owner[:10]}{slot}"


def firewall_policy(owner):
    """Return an nft JSON transaction, without flushing unrelated host rules."""
    table = "mls_public_" + _owner(owner)
    objects = [{"table": {"family": "inet", "name": table}}]
    for hook in ("input", "forward"):
        objects.append(
            {
                "chain": {
                    "family": "inet",
                    "table": table,
                    "name": hook,
                    "type": "filter",
                    "hook": hook,
                    "prio": -10,
                    "policy": "accept",
                }
            }
        )
        for slot in range(8):
            bridge = bridge_name(owner, slot)
            incoming = {
                "match": {"op": "==", "left": {"meta": {"key": "iifname"}}, "right": bridge}
            }
            established = {
                "match": {
                    "op": "in",
                    "left": {"ct": {"key": "state"}},
                    "right": {"set": ["established", "related"]},
                }
            }
            reply = {"match": {"op": "==", "left": {"ct": {"key": "direction"}}, "right": "reply"}}
            expressions = []
            if hook == "forward":
                outgoing = {
                    "match": {"op": "==", "left": {"meta": {"key": "oifname"}}, "right": bridge}
                }
                expressions.append([incoming, outgoing, {"accept": None}])
                other_public = {
                    "match": {
                        "op": "in",
                        "left": {"meta": {"key": "oifname"}},
                        "right": {"set": [bridge_name(owner, index) for index in range(8)]},
                    }
                }
                expressions.append([incoming, other_public, {"counter": None}, {"drop": None}])
            expressions.extend(
                (
                    [incoming, established, reply, {"accept": None}],
                    [incoming, {"counter": None}, {"drop": None}],
                )
            )
            for expression in expressions:
                objects.append(
                    {"rule": {"family": "inet", "table": table, "chain": hook, "expr": expression}}
                )
    return {"nftables": [{"add": item} for item in objects]}


def _canonical(document):
    """Normalize nft JSON while preserving rule ordering and semantics."""

    def normalize(value):
        if isinstance(value, list):
            return [normalize(item) for item in value]

        if isinstance(value, dict):
            result = {key: normalize(item) for key, item in value.items()}

            match = result.get("match")
            if (
                isinstance(match, dict)
                and match.get("op") == "in"
                and isinstance(match.get("right"), dict)
                and "set" in match["right"]
            ):
                # nftables may serialize set membership as == with a set.
                match["op"] = "=="

            return result

        return value

    result = []

    for item in document["nftables"]:
        if "metainfo" in item:
            continue

        item = item.get("add", item)

        if len(item) != 1:
            raise ValueError("Unexpected nft object")

        kind, body = next(iter(item.items()))

        body = {key: value for key, value in body.items() if key not in {"handle", "index"}}

        if kind == "rule":
            body["expr"] = [expr for expr in body["expr"] if "counter" not in expr]

        body = normalize(body)
        result.append((kind, body))

    definitions = sorted(
        (item for item in result if item[0] != "rule"),
        key=lambda item: json.dumps(item, sort_keys=True),
    )

    rules = {}

    for kind, body in result:
        if kind == "rule":
            rules.setdefault(body["chain"], []).append(body)

    return definitions, rules


def policy_matches(actual, expected):
    try:
        return _canonical(actual) == _canonical(expected)
    except (KeyError, TypeError, ValueError, AttributeError):
        return False
