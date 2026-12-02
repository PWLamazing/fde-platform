"""Explicit recovery for an MR request rejected by GitLab's scope check."""

from .gitlab_mr import MRAdapter, MRConflict, ReconciliationRequired, TaskRevoked


def confirmed_draft(http, request, evidence):
    remote, _ = http._request('GET', '/merge_requests/' + str(evidence.iid))
    if (http._mr(request, remote) != evidence or remote.get('draft') is not True
            or not str(remote.get('title', '')).startswith('Draft:')):
        raise MRConflict('Draft MR confirmation unavailable')


def recover_mr_once(*, journal, http, request, operation_id, rejection):
    if not http.authorize(request):
        raise TaskRevoked('current publication authorization required')
    MRAdapter._branch(request, http.find_branch(request))
    matches = http.find_merge_requests(request)
    if matches:
        confirmed_draft(http, request, matches[0])
        return
    if (not isinstance(rejection, dict)
            or rejection.get('target_branch') != http.default_branch
            or rejection.get('path') != f'/api/v4/projects/{request.project_id}/merge_requests'):
        raise MRConflict('server rejection for this MR route and target is required')
    http._write_gate(request)
    journal.consume_operator_mr_creation(request, operation_id, rejection)
    created = http.create_merge_request(request)
    # Use an independent read before the ordinary workflow records completion.
    if http.find_merge_requests(request) != [created]:
        raise ReconciliationRequired('created Draft MR cannot yet be uniquely observed')
    confirmed_draft(http, request, created)
