"""Hand jobs to the worker through Cloud Tasks, which retries until one succeeds."""

import json

import aiohttp

METADATA_TOKEN = "http://metadata.google.internal/computeMetadata/v1/instance/service-accounts/default/token"
DEADLINE = "1800s"  # the longest Cloud Tasks waits; the worker's request timeout matches


class CloudTasks:
    def __init__(self, queue: str, worker_url: str, service_account: str):
        self.queue, self.worker_url, self.service_account = queue, worker_url, service_account

    async def enqueue(self, job_id: int) -> None:
        task = {
            "dispatchDeadline": DEADLINE,
            "httpRequest": {
                "url": f"{self.worker_url}/jobs/{job_id}",
                "httpMethod": "POST",
                # The worker is private. Cloud Run checks this identity before our code runs.
                "oidcToken": {"serviceAccountEmail": self.service_account, "audience": self.worker_url},
            },
        }
        async with aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=20), raise_for_status=True) as http:
            async with http.get(METADATA_TOKEN, headers={"Metadata-Flavor": "Google"}) as response:
                token = (await response.json(content_type=None))["access_token"]
            async with http.post(
                f"https://cloudtasks.googleapis.com/v2/{self.queue}/tasks",
                data=json.dumps({"task": task}),
                headers={"Authorization": f"Bearer {token}", "Content-Type": "application/json"},
            ):
                pass
