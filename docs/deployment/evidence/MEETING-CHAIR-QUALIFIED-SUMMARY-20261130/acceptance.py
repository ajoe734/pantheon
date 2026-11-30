#!/usr/bin/env python3
"""Bounded read-only acceptance against the existing authenticated BFF detail."""
import argparse
import json
import os
import urllib.error
import urllib.parse
import urllib.request

HISTORICAL_ID = 'mtg-c7bc36c4e4522551'
PLACEHOLDER = 'Synthesis empty or unreadable (model_output_missing); recorded as REVIEW with no proposal.'


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--meeting-id', default=HISTORICAL_ID)
    parser.add_argument('--future', action='store_true', help='Verify an ordinary future no-proposal closure')
    args = parser.parse_args()
    origin = os.environ['PANTHEON_ACCEPTANCE_BFF_ORIGIN'].rstrip('/')
    token = os.environ['PANTHEON_ACCEPTANCE_BFF_TOKEN']
    parsed = urllib.parse.urlsplit(origin)
    assert parsed.scheme in {'https', 'http'} and parsed.netloc and not parsed.username
    assert not parsed.query and not parsed.fragment
    path = '/bff/management/meetings/' + urllib.parse.quote(args.meeting_id, safe='')
    request = urllib.request.Request(origin + path,
        headers={'Authorization': 'Bearer ' + token, 'Accept': 'application/json'}, method='GET')
    # Never follow an auth-bearing request to another origin.
    class NoRedirect(urllib.request.HTTPRedirectHandler):
        def redirect_request(self, req, fp, code, msg, headers, newurl):
            return None
    with urllib.request.build_opener(NoRedirect).open(request, timeout=15) as response:
        raw = response.read(1048577)
    assert len(raw) <= 1048576, 'detail exceeded 1 MiB probe bound'
    envelope = json.loads(raw)
    detail = envelope.get('data', envelope)
    synth = detail['synthesis']
    summary, reason = synth['summary'], synth['no_action_reason']
    assert detail['meeting_id'] == args.meeting_id
    assert detail['status'] == 'closed'
    assert isinstance(reason, str) and reason.strip() and reason != PLACEHOLDER
    assert not synth['proposals'] and not synth.get('actions') and not detail.get('actions')
    if args.future:
        assert synth['outcome'] == detail['outcome'] == 'completed_no_proposal'
        assert summary.strip() and not summary.startswith('Synthesis empty or unreadable')
        assert not detail.get('synthesis_unreadable_reason')
    else:
        assert args.meeting_id == HISTORICAL_ID, 'historical acceptance is scoped to W49'
        assert synth['outcome'] == detail['outcome'] == 'REVIEW'
        assert detail['synthesis_unreadable_reason'] == 'model_output_missing'
        assert summary.startswith(PLACEHOLDER + ' Recorded no-action reason (historical REVIEW unchanged): ')
        assert summary.endswith(reason.strip())
        assert 'rt-action-ac71eba28b4007b1941a4c4adceab910' in reason
        assert not synth.get('action_reviews')
        assert any(r.get('reason') == 'invalid_review_criterion_or_evidence'
                   for r in synth.get('rejected_actions', []))
    print(json.dumps({'passed': True, 'meeting_id': args.meeting_id,
        'mode': 'future' if args.future else 'historical', 'outcome': synth['outcome'],
        'cause': detail.get('synthesis_unreadable_reason'), 'reason_visible_in_conclusion': reason.strip() in summary,
        'requests': 1, 'method': 'GET', 'response_bytes': len(raw)}))


if __name__ == '__main__':
    main()
