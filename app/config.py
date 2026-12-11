from pydantic_settings import BaseSettings


class Settings(BaseSettings):
    supabase_url: str
    supabase_key: str
    supabase_service_key: str
    stripe_secret_key: str
    stripe_webhook_secret: str
    stripe_price_id: str
    export_api_key: str = ""
    base_url: str = "http://localhost:8000"
    success_url: str = "http://localhost:3000/success"
    cancel_url: str = "http://localhost:3000/cancel"
    free_tier_enabled: bool = False
    frontend_url: str = "http://localhost:3000"
    founder_coupon_id: str = ""
    # The $4.99 founding offer is closed (Dustin, 2026-12-11). Set FOUNDER_OFFER_OPEN=true
    # to apply founder_coupon_id at checkout again. Existing subscriptions keep their coupon.
    founder_offer_open: bool = False
    stripe_gift_price_id: str = ""  # optional; gift checkout sets $49.99 CAD inline when unset
    paywall_email_dry_run: bool = True

    model_config = {"env_file": ".env", "extra": "ignore"}


settings = Settings()
