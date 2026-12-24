"""Report a user's pending jobs and staged imports."""
from django.core.management.base import BaseCommand
from django.db.models import F

from clipshelf import lib, models
from clipshelf.management import user_for


class Command(BaseCommand):
    help = "List queued/retrying/blocked jobs (and import records) for one user."

    def add_arguments(self, parser):
        parser.add_argument("--user", required=True)
        parser.add_argument("--collection", default=None, help="restrict to collection UUID")

    def handle(self, *args, **options):
        user = user_for(options["user"])
        jobs = models.Job.objects.filter(capture__user=user)
        if options["collection"]:
            jobs = jobs.filter(collection_id=options["collection"])
        jobs = jobs.exclude(state="done").order_by(F("retry_at").asc(nulls_first=True), "id")
        for job in jobs:
            self.stdout.write(
                f"{str(job.id)[:8]} {job.state:8} acq={job.acquisition:9} "
                f"interp={job.interpretation:9} tries={job.attempts} "
                f"retry={job.retry_at.isoformat() if job.retry_at else '-':20} "
                f"{lib.strip_controls(job.url)}")
            if job.error:
                self.stdout.write(
                    f"         error: {lib.strip_controls(job.error)[:200]}")
        imports = (models.ImportRecord.objects.filter(user=user)
                   .exclude(manifest__status=models.ImportRecord.Status.DONE)
                   .order_by("-created_at"))
        for record in imports:
            self.stdout.write(
                f"import  {str(record.id)[:8]} status={record.manifest.get('status', '?'):8} "
                f"{lib.strip_controls(record.manifest.get('error') or '')}")
        total = jobs.count()
        self.stdout.write(self.style.SUCCESS(
            f"{total} pending job(s), {imports.count()} open import(s) for {user.email}"))
