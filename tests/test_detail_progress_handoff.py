"""Status observation shares the real child polling/drain path."""
from backend.audit_agent.crawler_adapter import MediaCrawlerAdapter
from test_crawler_adapter_output_handoff import handoff  # noqa: F401


def test_diagnostic_poll_reads_published_output_after_final_handoff(handoff, monkeypatch):
    locked = MediaCrawlerAdapter._run_command_locked
    observations = []

    def observed(self, *args, **kwargs):
        def observe(force):
            root, platform = args[1], args[2]
            output = self._load_platform_output(root, platform)
            observations.append((force, [row['aweme_id'] for row in output.contents]))
        return locked(self, *args, diagnostic_callback=observe, **kwargs)

    monkeypatch.setattr(MediaCrawlerAdapter, '_run_command_locked', observed)
    result = handoff.run()
    assert result.contents[0]['aweme_id'] == 'output-one'
    assert observations[-1] == (True, ['output-one'])
    assert handoff.events.index('final') < handoff.events.index('cleanup')
