from argparse import Namespace
from unittest import TestCase
from unittest.mock import Mock, patch

from github import GitHub, GitHubError
from master import (
    FACTORY, MAX_QUESTIONS, QUESTION_MARK, TARGET, Master, new_job, now, question_comment, question_text,
)
from roles.runner import build_prompt
from test_master import CUTOFF, issue

ASKED = "2026-12-07T10:00:00Z"
LATER = "2026-12-07T11:00:00Z"
QUESTION = "Which Trivy release should be packaged? The latest tag is v0.77.0."


def triage_result(**extra):
    return {"route": "DECISION", "difficulty": "medium", "recipe": "", "flags": ["new-recipe"],
            "reason": "No version given.", **extra}


class QuestionTextTests(TestCase):
    def test_question_is_one_bounded_paragraph_that_notifies_nobody(self):
        text = question_text("Which  release?\n\ncc @someone <!-- hidden --> ok")
        self.assertNotIn("\n", text)
        self.assertNotIn("@someone", text)
        self.assertNotIn("<!--", text)
        self.assertIn("Which release?", text)

    def test_unfit_questions_are_not_posted(self):
        for value in (None, "", "   ", 17, "x" * 501, "see /home/someone/notes for the answer"):
            with self.subTest(value=value):
                self.assertIsNone(question_text(value))

    def test_comment_quotes_the_question_and_says_whose_reply_counts(self):
        body = question_comment(QUESTION)
        self.assertIn(f"> {QUESTION}", body)
        self.assertIn("write access", body)
        self.assertTrue(body.endswith(QUESTION_MARK))


class GitHubQuestionTests(TestCase):
    def setUp(self):
        self.gh = GitHub(TARGET, FACTORY, TARGET)

    def test_replies_are_later_comments_by_people(self):
        rows = [
            {"id": 1, "user": {"login": "yggy-ai[bot]", "type": "Bot"}, "created_at": LATER},
            {"id": 2, "user": {"login": "early", "type": "User"}, "created_at": ASKED},
            {"id": 3, "user": {"login": "alice", "type": "User"}, "created_at": LATER},
            {"id": 4, "user": None, "created_at": LATER},
        ]
        with patch.object(self.gh, "request", return_value=rows) as request:
            replies = self.gh.issue_replies(17, ASKED)
        self.assertEqual(replies, [{"id": 3, "author": "alice", "created_at": LATER}])
        self.assertIn("since=2026-12-07T10%3A00%3A00Z", request.call_args.args[0])

    def test_write_access_is_what_the_repository_reports(self):
        for permission, expected in (("admin", True), ("maintain", True), ("write", True),
                                     ("triage", False), ("read", False), ("none", False)):
            with self.subTest(permission=permission), \
                    patch.object(self.gh, "request", return_value={"permission": permission}):
                self.assertEqual(self.gh.can_write("alice"), expected)
        with patch.object(self.gh, "request", side_effect=GitHubError("missing", 404)):
            self.assertFalse(self.gh.can_write("alice"))
        with patch.object(self.gh, "request") as request:
            self.assertFalse(self.gh.can_write("../../orgs/x"))
            self.assertFalse(self.gh.can_write("yggy-ai[bot]"))
            request.assert_not_called()

    def test_posting_and_reading_one_comment(self):
        with patch.object(self.gh, "request", return_value={"id": 9, "created_at": ASKED}) as request:
            self.assertEqual(self.gh.create_issue_comment(17, "body"), {"id": 9, "created_at": ASKED})
        self.assertEqual(request.call_args.kwargs, {"method": "POST", "body": {"body": "body"}})
        row = {"user": {"login": "alice"}, "created_at": LATER, "body": " v0.77.0 " + "x" * 2000,
               "issue_url": f"https://api.github.com/repos/{TARGET}/issues/17"}
        with patch.object(self.gh, "request", return_value=row):
            comment = self.gh.issue_comment(3)
        self.assertEqual((comment["author"], len(comment["body"])), ("alice", 1500))
        with patch.object(self.gh, "request", side_effect=GitHubError("gone", 404)):
            self.assertEqual(self.gh.issue_comment(3)["body"], "")


class AskInIssueTests(TestCase):
    def setUp(self):
        self.github = Mock(target=TARGET, factory=FACTORY, push=TARGET)
        self.github.issue_body.return_value = ""
        self.github.issue_comments.return_value = []
        self.github.create_issue_comment.return_value = {"id": 100, "created_at": ASKED}
        self.agent = Mock()
        self.master = Master(self.github, Mock(), self.agent, Namespace(label_batch=12, daily_calls=10, strong_model=None))
        self.master.data = {"cutoff": CUTOFF, "jobs": {}, "day": now()[:10], "calls": 0, "bootstrapped": True}
        self.job = new_job()

    def triage(self, **extra):
        self.agent.run.return_value = (triage_result(**extra), {"harness": "test"})
        self.assertTrue(self.master.advance(issue(), self.job))

    def comment(self, author="alice", body="Package v0.77.0."):
        return {"author": author, "created_at": LATER, "body": body,
                "issue_url": f"https://api.github.com/repos/{TARGET}/issues/17"}

    def test_a_triage_question_is_posted_once_and_the_job_waits(self):
        self.triage(question=QUESTION)
        self.assertEqual(self.job["phase"], "decision")
        self.assertEqual(self.job["question"], {"comment": 100, "at": ASKED})
        number, body = self.github.create_issue_comment.call_args.args
        self.assertEqual(number, 17)
        self.assertIn(QUESTION, body)

        self.github.issue_replies.return_value = []
        self.assertFalse(self.master.advance(issue(), self.job))
        self.github.create_issue_comment.assert_called_once()
        self.agent.run.assert_called_once()

    def test_no_question_no_comment(self):
        self.triage()
        self.triage_stopped_without_asking()
        self.job = new_job()
        self.triage(question="x" * 501)
        self.triage_stopped_without_asking()

    def triage_stopped_without_asking(self):
        self.assertEqual(self.job["phase"], "decision")
        self.assertNotIn("question", self.job)
        self.github.create_issue_comment.assert_not_called()

    def test_work_that_proceeds_or_has_a_pr_is_not_asked_about(self):
        self.agent.run.return_value = ({"route": "WORK", "difficulty": "easy", "recipe": "T/Trivy", "flags": [],
                                        "reason": "Routine.", "question": QUESTION}, {"harness": "test"})
        self.assertTrue(self.master.advance(issue(), self.job))
        self.assertEqual(self.job["phase"], "work")
        job = {**new_job(), "pr": 5}
        self.master.ask(issue(), job, QUESTION)
        self.github.create_issue_comment.assert_not_called()
        self.assertNotIn("question", job)

    def test_a_failed_post_leaves_a_plain_decision(self):
        self.github.create_issue_comment.side_effect = GitHubError("Forbidden", 403)
        self.triage(question=QUESTION)
        self.assertEqual(self.job["phase"], "decision")
        self.assertNotIn("question", self.job)

    def test_only_a_reply_with_write_access_resumes_the_issue(self):
        self.triage(question=QUESTION)
        self.github.issue_replies.return_value = [
            {"id": 100, "author": "alice", "created_at": LATER},
            {"id": 101, "author": "requester", "created_at": LATER},
        ]
        self.github.can_write.side_effect = lambda login: login == "alice"
        self.assertFalse(self.master.advance(issue(), self.job))
        self.assertEqual(self.job["phase"], "decision")
        self.github.issue_replies.assert_called_with(17, ASKED)

        self.github.issue_replies.return_value.append({"id": 102, "author": "alice", "created_at": LATER})
        self.github.issue_comment.return_value = self.comment()
        self.agent.run.return_value = ({"route": "WORK", "difficulty": "medium", "recipe": "T/Trivy",
                                        "flags": ["new-recipe"], "reason": "Version chosen."}, {"harness": "test"})
        self.assertTrue(self.master.advance(issue(), self.job))
        self.assertEqual(self.job["phase"], "work")
        self.assertNotIn("question", self.job)
        self.assertEqual(self.job["answers"], [{"comment": 102, "author": "alice", "at": LATER}])
        data = self.agent.run.call_args.args[2]
        self.assertEqual(data["maintainer_answers"], [{"author": "alice", "at": LATER, "answer": "Package v0.77.0."}])

    def test_answers_are_read_from_the_issue_and_dropped_when_they_no_longer_stand(self):
        self.job["answers"] = [{"comment": 102, "author": "alice", "at": LATER}]
        for comment in (self.comment(author="mallory"), self.comment(body=""),
                        {**self.comment(), "issue_url": f"https://api.github.com/repos/{TARGET}/issues/18"}):
            self.github.issue_comment.return_value = comment
            self.assertEqual(self.master.maintainer_answers(issue(), self.job), [])
        self.github.issue_comment.side_effect = GitHubError("unavailable", 502)
        self.assertEqual(self.master.maintainer_answers(issue(), self.job), [])

    def test_unreadable_replies_keep_the_job_waiting(self):
        self.triage(question=QUESTION)
        self.github.issue_replies.side_effect = GitHubError("unavailable", 502)
        self.assertFalse(self.master.advance(issue(), self.job))
        self.assertIn("question", self.job)

    def test_questions_per_issue_are_limited(self):
        self.job["questions"] = MAX_QUESTIONS
        self.triage(question=QUESTION)
        self.github.create_issue_comment.assert_not_called()

    def test_a_worker_question_is_asked_before_a_pr_exists(self):
        self.job.update(phase="decision")
        self.master.ask(issue(), self.job, QUESTION)
        self.assertEqual(self.job["questions"], 1)
        self.assertEqual(self.job["question"]["comment"], 100)


class AnswerPromptTests(TestCase):
    def test_answers_are_trusted_and_kept_out_of_the_untrusted_input(self):
        answers = [{"author": "alice", "at": LATER, "answer": "Package v0.77.0."}]
        prompt = build_prompt("triage", {"title": "Trivy", "maintainer_answers": answers})
        trusted, untrusted = prompt.split("Input JSON follows.")
        self.assertIn("Package v0.77.0.", trusted)
        self.assertIn("write access", trusted)
        self.assertNotIn("Package v0.77.0.", untrusted)
        self.assertNotIn("maintainer_answers", build_prompt("triage", {"title": "Trivy"}).split("Input JSON")[1])
