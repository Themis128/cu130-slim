"""Regression: facebook OAuth client must not use retired Graph v5.0 endpoints.

httpx_oauth.clients.facebook.FacebookOAuth2 hardcodes
graph.facebook.com/v5.0 for authorize/token/profile — v5.0 is retired,
so every token exchange 400s and facebook-lane callbacks (facebook,
whatsapp, messenger, instagram-onboarding) die after consent. The
facebook_client must be a BaseOAuth2 built via facebook_graph_url.
"""

from app.api import auth


def test_facebook_client_uses_current_graph_version():
    from app.services.meta_graph import FACEBOOK_GRAPH_VERSION

    assert auth.facebook_client.access_token_endpoint == (
        f"https://graph.facebook.com/{FACEBOOK_GRAPH_VERSION}/oauth/access_token"
    )
    assert "/v5.0/" not in auth.facebook_client.access_token_endpoint


def test_facebook_client_authorize_endpoint():
    assert auth.facebook_client.authorize_endpoint == "https://www.facebook.com/dialog/oauth"


def test_facebook_client_named_facebook():
    # globals()["facebook_client"] lookup in the callback relies on name
    assert auth.facebook_client.name == "facebook"
