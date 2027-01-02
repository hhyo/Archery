from django.template.loader import render_to_string
from django.test import SimpleTestCase, override_settings
from django.utils import translation


class ServerTimeHintTests(SimpleTestCase):
    def render(self, language):
        with translation.override(language):
            return render_to_string("server_time_hint.html", {"hint_id": "example"})

    def test_names_the_server_time_zone(self):
        self.assertIn("服务器时间（Asia/Shanghai）", self.render("zh-hans"))

        html = self.render("en")
        self.assertIn('data-zone="Asia/Shanghai"', html)
        self.assertIn("Server time (Asia/Shanghai)", html)
        self.assertIn('data-local-label="Your local time"', html)

    @override_settings(TIME_ZONE="America/Edmonton")
    def test_follows_the_configured_time_zone(self):
        self.assertIn('data-zone="America/Edmonton"', self.render("en"))
