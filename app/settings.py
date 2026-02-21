from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):
    model_config = SettingsConfigDict(
        env_prefix="FREIGHTOPS_",
        env_file=".env",
        extra="ignore",
    )

    db_url: str = "sqlite:///./freightops.db"
    app_name: str = "FreightOps EDI 214"
    environment: str = "dev"
    jwt_secret: str = "freightops-dev-secret-change-me-in-prod"
    ollama_url: str = "http://localhost:11434"
    ollama_model: str = "llama3.1:8b-instruct-q5_K_M"


settings = Settings()
