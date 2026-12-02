"""Explicit one-shot recovery using Git's exact empty-ref compare-and-create."""
import time
from .git_publish import BareGitPublisher
from .gitlab_mr import TaskRevoked, ReconciliationRequired


def recover_branch_once(*,journal,publisher,http,request,operation_id):
    if not isinstance(publisher,BareGitPublisher) or not journal.is_current(request):
        raise TaskRevoked('current guarded create-only Git publisher required')
    existing=http.find_branch(request)
    if existing is not None:
        return existing
    if http.find_merge_requests(request):
        raise TaskRevoked('MR without source branch requires separate reconciliation')
    http._write_gate(request)
    proof={'strategy':'git-create-only-empty-lease-v1','branch':request.branch,
           'head_sha':request.head_sha,'project_id':request.project_id,
           'branch_absent':True,'mr_count':0,'observed_at':int(time.time())}
    journal.consume_operator_branch_creation(request,operation_id,proof)
    # BareGitPublisher always uses --atomic and --force-with-lease=<ref>:
    # with an empty expectation. Never turn this into force or an HTTP commit.
    publisher.publish(request)
    verified=http.find_branch(request)
    if verified is None:
        raise ReconciliationRequired('create-only push remains unobserved; no further writes authorized')
    return verified
