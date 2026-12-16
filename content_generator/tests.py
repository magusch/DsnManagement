import json
from datetime import timedelta
from unittest import mock

from django.contrib.auth.models import User
from django.forms import modelform_factory
from django.utils import timezone
from django.test import RequestFactory, SimpleTestCase

from . import views
from .admin import PostingScheduleAdmin, SlotFilter, _human_delta
from .models import FilterSet, PostingSchedule
from .utils import render_post_html


class RenderPostHtmlTests(SimpleTestCase):
    """The channel preview must accept both markdown dialects and stay safe."""

    def render(self, content, image=None):
        return str(render_post_html(content, image))

    def test_classic_markdown_bold_and_heading(self):
        html = self.render("## Тема\r\n\r\n**Советую сходить:**")
        self.assertIn('<b class="tg-post-heading">Тема</b>', html)
        self.assertIn("<b>Советую сходить:</b>", html)
        self.assertIn("<br><br>", html)  # blank line kept

    def test_markdown_v2_formatting(self):
        html = self.render("*bold* _italic_ ~strike~ ||spoiler|| `code` \\- escaped")
        self.assertIn("<b>bold</b>", html)
        self.assertIn("<i>italic</i>", html)
        self.assertIn("<s>strike</s>", html)
        self.assertIn('<span class="tg-spoiler">spoiler</span>', html)
        self.assertIn("<code>code</code>", html)
        self.assertIn("- escaped", html)
        self.assertNotIn("\\-", html)

    def test_links_and_media_placeholder(self):
        html = self.render("![](tg://photo?id=ev1) [ок](https://a.b/?x=1&y=2)")
        self.assertIn('<span class="tg-post-media">🖼 фото ev1</span>', html)
        self.assertIn('<a href="https://a.b/?x=1&amp;y=2" target="_blank" rel="noopener">ок</a>', html)

    def test_underscores_inside_words_are_not_italic(self):
        self.assertIn("snake_case_name", self.render("snake_case_name"))

    def test_html_is_escaped_and_unsafe_urls_dropped(self):
        html = self.render('<script>alert(1)</script> [x](javascript:alert(1))')
        self.assertNotIn("<script>", html)
        self.assertIn("&lt;script&gt;", html)
        self.assertNotIn("javascript:", html)

    def test_image_and_empty_content(self):
        self.assertIn('<img class="tg-post-image" src="https://i/x.png"', self.render("текст", "https://i/x.png"))
        self.assertIn("tg-post-empty", self.render(""))


class ThemePostViewTests(SimpleTestCase):
    """Theme-post button talks to the channel API and renders the result."""

    def setUp(self):
        self.factory = RequestFactory()
        self.user = User(username="staff", is_staff=True, is_active=True)

    def call(self, view, data, api_json, status_code=200, city="spb"):
        request = self.factory.post("/content_generator/theme-post/", data)
        request.user = self.user
        request.city = city
        response = mock.Mock(status_code=status_code)
        response.json.return_value = api_json
        with mock.patch("events.utils.requests.post", return_value=response) as post, \
             mock.patch("events.utils.requests.get", return_value=response) as get:
            result = view(request)
        self.calls = {"post": post, "get": get}
        return result.status_code, json.loads(result.content)

    def test_queues_task_with_api_payload(self):
        code, body = self.call(views.theme_post_view,
                               {"filter_set_id": "3", "dry_run": "1"},
                               {"message": "queued", "task_id": "tid"})
        self.assertEqual(code, 200)
        self.assertEqual(body, {"status": "pending", "task_id": "tid", "dry_run": True})

        _, kwargs = self.calls["post"].call_args
        self.assertEqual(kwargs["json"], {"filter_set_id": 3, "dry_run": True, "city": "spb"})

    def test_empty_filter_set_means_auto_theme(self):
        self.call(views.theme_post_view, {"dry_run": "0"}, {"task_id": "tid"}, city="kzn")
        _, kwargs = self.calls["post"].call_args
        self.assertEqual(kwargs["json"], {"filter_set_id": None, "dry_run": False, "city": "kzn"})

    def test_all_cities_mode_refused(self):
        code, body = self.call(views.theme_post_view, {"dry_run": "1"}, {}, city="all")
        self.assertEqual(code, 400)
        self.calls["post"].assert_not_called()

    def test_bad_filter_set_id_rejected(self):
        code, body = self.call(views.theme_post_view, {"filter_set_id": "oops"}, {})
        self.assertEqual(code, 400)
        self.assertIn("error", body)

    def test_api_error_reported(self):
        code, body = self.call(views.theme_post_view, {}, {"detail": "boom"}, status_code=500)
        self.assertEqual(code, 502)
        self.assertIn("boom", body["error"])

    def test_status_pending_then_rendered_post(self):
        code, body = self.call(views.theme_post_status_view,
                               {"task_id": "tid", "dry_run": "1"},
                               {"status": "pending"})
        self.assertEqual((code, body), (200, {"status": "pending"}))

        code, body = self.call(views.theme_post_status_view,
                               {"task_id": "tid", "dry_run": "1"},
                               {"status": "success",
                                "result": {"content": "**Кино**", "theme": "Кино"}})
        self.assertEqual(code, 200)
        self.assertTrue(body["dry_run"])
        self.assertEqual(body["theme"], "Кино")
        self.assertIn("<b>Кино</b>", body["content_html"])

    def test_failed_task_reported(self):
        code, body = self.call(views.theme_post_status_view,
                              {"task_id": "tid"},
                              {"status": "failed", "error": "boom"})
        self.assertEqual(body, {"error": "boom"})


class FilterTypeChoicesTests(SimpleTestCase):
    """A theme must survive an admin save: the bot rotates only on 'semantic'."""

    def test_semantic_is_a_declared_choice(self):
        choices = dict(FilterSet._meta.get_field("filter_type").choices)
        self.assertIn("semantic", choices)

    def test_admin_form_accepts_and_keeps_semantic(self):
        form_class = modelform_factory(
            FilterSet, fields=["name", "filter_type", "is_active", "filter_params"]
        )
        form = form_class(data={
            "name": "Кино на этой неделе",
            "filter_type": "semantic",
            "is_active": "on",
            "filter_params": '{"theme": "кино"}',
        })

        self.assertTrue(form.is_valid(), form.errors)
        self.assertEqual(form.cleaned_data["filter_type"], "semantic")


class SlotStateTests(SimpleTestCase):
    """The schedule list has to say out loud when a slot will not fire."""

    def state(self, **kwargs):
        schedule = PostingSchedule(**kwargs)
        return str(PostingScheduleAdmin.slot_state(None, schedule))

    def test_upcoming_slot_shows_time_left(self):
        state = self.state(
            status="ReadyToPost",
            scheduled_time=timezone.now() + timedelta(hours=2, minutes=30),
        )
        self.assertIn("через 2 ч 30 мин", state)

    def test_slot_inside_the_grace_is_publishing(self):
        state = self.state(
            status="ReadyToPost", scheduled_time=timezone.now() - timedelta(minutes=3)
        )
        self.assertIn("публикуется", state)

    def test_missed_slot_is_flagged_red(self):
        state = self.state(
            status="ReadyToPost", scheduled_time=timezone.now() - timedelta(hours=4)
        )
        self.assertIn("просрочен на 4 ч", state)
        self.assertIn("#ba2121", state)

    def test_posted_slot_shows_when_it_went_out(self):
        posted_at = timezone.now() - timedelta(days=1)
        state = self.state(
            status="Posted", is_posted=True,
            scheduled_time=posted_at, posted_at=posted_at,
        )
        self.assertIn("опубликован", state)
        self.assertIn(timezone.localtime(posted_at).strftime("%d.%m %H:%M"), state)

    def test_non_ready_status_is_shown_as_is(self):
        self.assertEqual(
            self.state(status="Spam", scheduled_time=timezone.now() + timedelta(days=1)),
            "Spam",
        )

    def test_skipped_status_is_shown_in_russian(self):
        self.assertEqual(
            self.state(status="Skipped", scheduled_time=timezone.now() - timedelta(days=1)),
            "Пропущен",
        )


class HumanDeltaTests(SimpleTestCase):
    def test_formats_days_hours_minutes(self):
        self.assertEqual(_human_delta(timedelta(days=2, hours=3, minutes=4)), "2 д 3 ч 4 мин")

    def test_minutes_only(self):
        self.assertEqual(_human_delta(timedelta(minutes=35)), "35 мин")

    def test_sub_minute_still_reads_as_minutes(self):
        self.assertEqual(_human_delta(timedelta(seconds=20)), "0 мин")

    def test_negative_delta_uses_magnitude(self):
        self.assertEqual(_human_delta(timedelta(hours=-4)), "4 ч")


class SlotFilterTests(SimpleTestCase):
    def test_offers_the_slices_the_toolbar_links_to(self):
        keys = [key for key, _ in SlotFilter.lookups(None, None, None)]
        self.assertEqual(keys, ["upcoming", "today", "overdue", "posted"])
