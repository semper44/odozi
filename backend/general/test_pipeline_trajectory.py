import json
from unittest.mock import Mock, patch

from django.test import SimpleTestCase

from agents.evals.evaluation import evaluate_trajectory
from agents.tasks import run_agentic_pipeline


class PipelineTrajectoryTests(SimpleTestCase):
    """Exercise the dispatch path with GitHub and channel calls kept offline."""

    def _run_pipeline(self, verification_result):
        events = []
        dispatch_payloads = []
        response = Mock(status_code=204, text="")

        def verify_repository(*args, **kwargs):
            events.append("verify_repository_and_branch") #pretend that the operation happened and record that it was called
            return verification_result

        def fake_post(*args, **kwargs):
            events.append("dispatch_workflow") #pretend that the operation happened and record that it was called
            dispatch_payloads.append(kwargs["json"]) 
            return response

        channel_layer = Mock()
        with (
            patch("agents.tasks.get_channel_layer", return_value=channel_layer),
            patch("agents.tasks.async_to_sync", side_effect=lambda callback: callback),
            patch(
                "agents.tasks.get_installation_access_token",
                side_effect=lambda _: events.append("get_github_token") or "fake-token",
            ),
            patch("agents.tasks.ensure_orchestrator_yaml_is_online", side_effect=verify_repository),
            patch("agents.tasks.requests.post", side_effect=fake_post),
            patch("agents.tasks.RepoEnvKey.objects.filter", return_value=Mock(values_list=Mock(return_value=[]))),
        ):
            result = run_agentic_pipeline.run(
                channel_name="test-channel",
                repo_owner="example-owner",
                repo_name="odozi",
                default_branch="main",
                repo_data=[],
                target_branch="main",
                installation_id=123,
                user_requested_rules={"pytest": {}},
                pipeline_id="pipeline-test",
            )

        print({"events":events}, {"dispatch_payloads":dispatch_payloads}, {"result":result})

        return events, dispatch_payloads, result

    def test_repository_verification_happens_before_workflow_dispatch(self):
        events, dispatch_payloads, result = self._run_pipeline(
            {"status": "success", "repo": "odozi"}
        )

        expected_dag = [
            ["get_github_token", "verify_repository_and_branch"],
            ["verify_repository_and_branch", "dispatch_workflow"],
        ]
        self.assertEqual(evaluate_trajectory(events, expected_dag), [])
        self.assertEqual(result["status"], "success")
        self.assertEqual(dispatch_payloads[0]["ref"], "main")
        self.assertEqual(
            json.loads(dispatch_payloads[0]["inputs"]["tools_list"]),
            ["pytest"],
        )

    def test_workflow_is_not_dispatched_when_repository_verification_fails(self):
        events, dispatch_payloads, result = self._run_pipeline(
            {"status": "failed", "message": "No repository match"}
        )

        failures = evaluate_trajectory(
            events,
            expected_dag=[["get_github_token", "verify_repository_and_branch"]],
            must_not_call=["dispatch_workflow"],
        )
        self.assertEqual(failures, [])
        self.assertEqual(dispatch_payloads, [])
        self.assertEqual(result["status"], "failed")

    def test_trajectory_checker_reports_wrong_order_and_forbidden_actions(self):
        failures = evaluate_trajectory(
            ["dispatch_workflow", "verify_repository_and_branch", "delete_repository"],
            expected_dag=[["verify_repository_and_branch", "dispatch_workflow"]],
            must_not_call=["delete_repository"],
        )

        self.assertEqual(len(failures), 2)

