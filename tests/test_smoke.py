import mcp_openai_ads


def test_version():
    assert mcp_openai_ads.__version__ == "0.1.0"
    assert mcp_openai_ads.SPEC_VERSION == "2.3.0"
