"""Offline MR orchestration prototype with injected platform and journal ports.

No HTTP implementation, credentials, API route, merge, or deployment code is
provided here. The PostgreSQL journal is exercised only in an isolated test
database. Live integration still requires independent verification of the
repair, policy and GitLab objects.
"""

from dataclasses import asdict, dataclass
import hashlib
import json
import re
from typing import Protocol
from uuid import UUID


class MRConflict(ValueError):
    pass


class ReconciliationRequired(RuntimeError):
    pass


class TaskRevoked(PermissionError):
    pass


@dataclass(frozen=True)
class RepairRequest:
    request_id: UUID
    task_id: UUID
    project_id: int
    base_sha: str
    head_sha: str
    patch_digest: str

    def validate(self):
        if not isinstance(self.request_id, UUID) or not isinstance(self.task_id, UUID):
            raise MRConflict('request and task identities must be UUIDs')
        if type(self.project_id) is not int or self.project_id <= 0:
            raise MRConflict('invalid GitLab project identity')
        for value, length in ((self.base_sha, 40), (self.head_sha, 40),
                              (self.patch_digest, 64)):
            if not isinstance(value, str) or not re.fullmatch('[0-9a-f]{' + str(length) + '}', value):
                raise MRConflict('invalid repair digest')
        if self.base_sha == self.head_sha:
            raise MRConflict('repair must change the pinned base')

    @property
    def branch(self) -> str:
        return f'fde/task-{self.task_id.hex}/repair-{self.request_id.hex}'

    @property
    def marker(self) -> str:
        return f'fde-action:{self.request_id}'

    @property
    def digest(self) -> str:
        return hashlib.sha256(json.dumps(asdict(self), default=str,
                                         sort_keys=True).encode()).hexdigest()


@dataclass(frozen=True)
class BranchEvidence:
    project_id: int
    name: str
    base_sha: str
    head_sha: str
    patch_digest: str
    marker: str


@dataclass(frozen=True)
class MREvidence:
    project_id: int
    iid: int
    url: str
    branch: str
    target: str
    head_sha: str
    marker: str
    state: str


@dataclass(frozen=True)
class ActionRecord:
    request_digest: str
    phase: str
    result: MREvidence | None = None


class Journal(Protocol):
    # Each operation must commit before returning. reserve and transition must
    # be atomic across processes; an in-memory dict is insufficient for live use.
    def reserve(self, request: RepairRequest) -> ActionRecord: ...
    def transition(self, request_id: UUID, expected: str, phase: str,
                   result: MREvidence | None = None) -> bool: ...


class Platform(Protocol):
    # Reads must provide independently verified branch/base/diff metadata.
    # Writes must never retarget main or widen the server-configured project.
    def find_branch(self, request: RepairRequest) -> BranchEvidence | None: ...
    def create_branch(self, request: RepairRequest) -> BranchEvidence: ...
    def find_merge_requests(self, request: RepairRequest) -> list[MREvidence]: ...
    def create_merge_request(self, request: RepairRequest) -> MREvidence: ...


class MRAdapter:
    def __init__(self, *, project_id: int, journal: Journal, platform: Platform,
                 is_current, default_branch='main'):
        self.project_id = project_id
        self.journal = journal
        self.platform = platform
        if not isinstance(default_branch, str) or not default_branch:
            raise MRConflict('configured target branch is required')
        self.default_branch = default_branch
        # Revalidate task/version/lease/policy/freeze at every attempt and write.
        self.is_current = is_current

    def _authorize(self, request):
        if request.project_id != self.project_id:
            raise MRConflict('project mapping mismatch')
        if not self.is_current(request):
            raise TaskRevoked('task or execution policy is no longer current')

    @staticmethod
    def _branch(request, branch):
        if branch != BranchEvidence(request.project_id, request.branch,
                                    request.base_sha, request.head_sha,
                                    request.patch_digest, request.marker):
            raise MRConflict('branch collision or repair evidence mismatch')

    @staticmethod
    def _mr(request, mr, default_branch='main'):
        if (not isinstance(mr, MREvidence)
                or mr.project_id != request.project_id or mr.branch != request.branch
                or mr.target != default_branch or mr.head_sha != request.head_sha
                or mr.marker != request.marker or mr.state != 'opened'
                or type(mr.iid) is not int or mr.iid <= 0 or not mr.url):
            raise MRConflict('merge request evidence mismatch')

    def execute(self, request: RepairRequest) -> MREvidence:
        request.validate()
        self._authorize(request)
        record = self.journal.reserve(request)
        if record.request_digest != request.digest:
            raise MRConflict('request identity reused with different repair')
        if record.phase == 'completed':
            self._mr(request, record.result, self.default_branch)
            self._branch(request, self.platform.find_branch(request))
            matches = self.platform.find_merge_requests(request)
            if len(matches) != 1 or matches[0] != record.result:
                raise MRConflict('completed MR or source branch changed; reconcile current evidence')
            return record.result

        branch = self.platform.find_branch(request)
        if branch is None:
            self._authorize(request)
            if not self.journal.transition(request.request_id, 'prepared', 'branch_inflight'):
                raise ReconciliationRequired('branch outcome unknown; query before any retry')
            # Any timeout, rejection or crash leaves durable inflight intent.
            branch = self.platform.create_branch(request)
        self._branch(request, branch)
        self.journal.transition(request.request_id, 'branch_inflight', 'branch_ready')
        self.journal.transition(request.request_id, 'prepared', 'branch_ready')

        matches = self.platform.find_merge_requests(request)
        if len(matches) > 1:
            raise MRConflict('multiple merge requests require reconciliation')
        if matches:
            mr = matches[0]
        else:
            self._authorize(request)
            if not self.journal.transition(request.request_id, 'branch_ready', 'mr_inflight'):
                raise ReconciliationRequired('MR outcome unknown; query before any retry')
            mr = self.platform.create_merge_request(request)
        self._mr(request, mr, self.default_branch)
        self._authorize(request)
        # Completion itself may race; the durable completed result is replayed
        # by subsequent calls after independent metadata checks above.
        if not self.journal.transition(request.request_id, 'mr_inflight', 'completed', mr):
            if not self.journal.transition(request.request_id, 'branch_ready', 'completed', mr):
                completed = self.journal.reserve(request)
                if (completed.request_digest != request.digest
                        or completed.phase != 'completed' or completed.result != mr):
                    raise ReconciliationRequired('MR exists but completion was not persisted')
        return mr
