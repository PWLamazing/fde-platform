"""Internal verification coordinator; no API route or live configuration."""

from .gitlab_mr import MRAdapter, MRConflict, TaskRevoked
from .git_publish import PublishingPlatform


class VerifiedMRWorkflow:
    def __init__(self, *, journal, platform, module_prefix, claimed_paths):
        self.journal = journal
        self.platform = platform
        self.module_prefix = module_prefix
        self.claimed_paths = tuple(claimed_paths)

    def execute(self, request):
        if not self.journal.is_current(request):
            raise TaskRevoked('task is no longer current')
        # Verify scope and content before any intent reservation or HTTP write.
        # Repeat on retries; a cached Worker report is never the authority.
        plan = self.platform.verify_repair(request, claimed_paths=self.claimed_paths,
                                            module_prefix=self.module_prefix)
        if (plan.base_sha != request.base_sha or plan.head_sha != request.head_sha
                or plan.digest != request.patch_digest):
            raise MRConflict('verified content plan does not match current repair')
        adapter = MRAdapter(project_id=request.project_id, journal=self.journal,
                            platform=self.platform, is_current=self.journal.is_current,
                            default_branch=self.platform.default_branch)
        return adapter.execute(request)


class GuardedPublicationWorkflow:
    """Local verification allows publication before the head exists remotely."""

    def __init__(self, *, journal, publisher, http, claimed_paths):
        if journal.publication_guard is None:
            raise ValueError('guarded PostgreSQL journal is required')
        self.journal, self.publisher, self.http = journal, publisher, http
        self.claimed_paths = tuple(claimed_paths)

    def execute(self, request):
        self.publisher.verify(request, claimed_paths=self.claimed_paths)
        if not self.journal.is_current(request):
            raise TaskRevoked('resource policy or supervisor evidence is no longer current')
        platform = PublishingPlatform(publisher=self.publisher, http=self.http)
        return MRAdapter(project_id=request.project_id, journal=self.journal, platform=platform,
                          is_current=self.journal.is_current,
                          default_branch=self.http.default_branch).execute(request)
