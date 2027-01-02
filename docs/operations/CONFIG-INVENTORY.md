# Gate · Источники конфигурации

[Программа #1008](https://github.com/markmalina/gate/issues/1008) · [F6](https://github.com/markmalina/gate/issues/1014) · [Регламент](https://github.com/markmalina/ai/blob/main/WORK-RULES.md)

Снимок структуры Settings из исходного кода. Сборка командой `python scripts/gate_config_inventory.py`. Действующие значения не читаются. Показаны только статические численные и логические значения по умолчанию для полей вне чувствительной категории. Остальные скрыты.

Среда имеет приоритет над .env. Отдельно указаны экспортируемые переменные из railway.toml. Совпадения по атрибуту и строковому имени служат указателями для проверки кода. Они могут включать одноимённые поля других классов. Динамические обращения требуют отдельного анализа.

| Имя | Тип | Alias | По умолчанию | Источник | Потенциальные потребители в app | Класс |
|---|---|---|---|---|---|---|
| database_url | str | DATABASE_URL | скрыто | env | api/personal_stage.py, main.py, personal_telegram/product_bridge.py, personal_telegram/runtime_cli.py, personal_telegram/s2_session_recovery.py, personal_telegram/s3_schema.py, personal_telegram/s3_stage.py, personal_telegram/work_stage.py, worker/audio_initial.py, worker/audio_inventory.py, worker/become_pilot_maintenance.py, worker/reply_send_recovery.py, worker/telegram_processing.py | чувствительное |
| telegram_bot_token | str | TELEGRAM_BOT_TOKEN | скрыто | env | api/mcp_attachments.py, api/mcp_telegram_voice.py, api/sprint15b_routes.py, core/telegram_connectors.py, main.py, services/telegram_webhook.py, worker/telegram_processing.py, worker/telegram_voice_wiring.py | чувствительное |
| telegram_bot_username | str | TELEGRAM_BOT_USERNAME | скрыто | env | api/acceptance_entry.py, api/owner_tasks.py, api/routes.py, api/scoped_admin.py, api/sprint14_routes.py, api/sprint14b_routes.py, api/sprint15b_routes.py, api/sprint16_raw_routes.py, api/sprint16d_clean_inbox_routes.py, api/sprint17_send_draft_routes.py, api/sprint18b_draft_ux_routes.py, api/sprint9_routes.py, application/mcp_status.py, core/telegram_connectors.py, infrastructure/acceptance_run.py, infrastructure/sequence_notice.py, worker/telegram_processing.py | чувствительное |
| telegram_webhook_secret | SecretStr | TELEGRAM_WEBHOOK_SECRET | скрыто | env | api/routes.py, api/sprint10_routes.py, api/sprint14_routes.py, api/sprint15b_routes.py, api/sprint9_routes.py, api/telegram_ingress.py, core/telegram_connectors.py, services/telegram.py, services/telegram_webhook.py | чувствительное |
| telegram_alpha_bot_token | SecretStr | TELEGRAM_ALPHA_BOT_TOKEN | скрыто | env | api/alpha_admin_routes.py, api/alpha_telegram_ingress.py, api/mcp_status.py, core/telegram_connectors.py, infrastructure/alpha_owner_test_runtime.py, infrastructure/telegram_webhook_status.py, services/telegram_alpha_webhook.py, worker/telegram_processing.py | чувствительное |
| telegram_alpha_bot_username | str | TELEGRAM_ALPHA_BOT_USERNAME | скрыто | env | api/alpha_admin_routes.py, api/mcp_status.py, core/telegram_connectors.py, infrastructure/telegram_webhook_status.py, worker/alpha_shadow.py, worker/telegram_processing.py | чувствительное |
| telegram_alpha_webhook_secret | SecretStr | TELEGRAM_ALPHA_WEBHOOK_SECRET | скрыто | env | api/alpha_admin_routes.py, api/alpha_telegram_ingress.py, api/mcp_status.py, core/telegram_connectors.py, services/telegram_alpha_webhook.py, worker/telegram_processing.py | чувствительное |
| telegram_beta_bot_token | SecretStr | TELEGRAM_BETA_BOT_TOKEN | скрыто | env | core/telegram_connectors.py, infrastructure/beta_connector_binding.py, infrastructure/telegram_webhook_status.py, main.py, services/telegram_beta_webhook.py, worker/beta_space.py, worker/telegram_processing.py | чувствительное |
| telegram_beta_bot_username | str | TELEGRAM_BETA_BOT_USERNAME | скрыто | env | core/telegram_connectors.py, infrastructure/beta_connector_binding.py, infrastructure/telegram_webhook_status.py, worker/telegram_processing.py | чувствительное |
| telegram_beta_webhook_secret | SecretStr | TELEGRAM_BETA_WEBHOOK_SECRET | скрыто | env | api/beta_telegram_ingress.py, core/telegram_connectors.py, infrastructure/beta_connector_binding.py, services/telegram_beta_webhook.py, worker/telegram_processing.py | чувствительное |
| telegram_become_bot_token | SecretStr | TELEGRAM_BECOME_BOT_TOKEN | скрыто | env | core/telegram_connectors.py, infrastructure/alpha_owner_test_runtime.py, infrastructure/become_connector_binding.py, services/telegram_become_webhook.py, worker/become_pilot_maintenance.py, worker/telegram_processing.py | чувствительное |
| telegram_become_bot_username | str | TELEGRAM_BECOME_BOT_USERNAME | скрыто | env | core/telegram_connectors.py, infrastructure/become_connector_binding.py, worker/telegram_processing.py | чувствительное |
| telegram_become_webhook_secret | SecretStr | TELEGRAM_BECOME_WEBHOOK_SECRET | скрыто | env | api/become_telegram_ingress.py, core/telegram_connectors.py, infrastructure/become_connector_binding.py, services/telegram_become_webhook.py, worker/telegram_processing.py | чувствительное |
| telegram_aqub_bot_token | SecretStr | TELEGRAM_AQUB_BOT_TOKEN | скрыто | env | api/aqub_telegram.py, infrastructure/aqub_general_release_replay.py, services/telegram_aqub_webhook.py, worker/aqub_food_media.py | чувствительное |
| telegram_aqub_bot_username | str | TELEGRAM_AQUB_BOT_USERNAME | скрыто | env | проверить вручную | чувствительное |
| telegram_aqub_webhook_secret | SecretStr | TELEGRAM_AQUB_WEBHOOK_SECRET | скрыто | env | api/aqub_telegram.py, services/telegram_aqub_webhook.py | чувствительное |
| gate_env | str | GATE_ENV | скрыто | env | api/acceptance_entry.py, api/mcp_agent_reads.py, api/mcp_status.py, api/personal_product_mcp.py, api/routes.py, api/sprint14b_routes.py, api/story_readiness.py, application/mcp_status.py, infrastructure/beta_space.py, infrastructure/beta_wedding_binding.py, infrastructure/openai_project_budget.py, main.py, personal_telegram/s3_schema.py, personal_telegram/work_stage.py, services/telegram_beta_webhook.py, worker/openai_recovery.py | служебное |
| gate_default_mode | str | GATE_DEFAULT_MODE | скрыто | env | api/routes.py, application/mcp_status.py | служебное |
| action_bearer_token | str | ACTION_BEARER_TOKEN | скрыто | env | проверить вручную | чувствительное |
| admin_bearer_token | str | ADMIN_BEARER_TOKEN | скрыто | env | api/admin_auth.py, api/sprint10_routes.py, services/telegram.py | чувствительное |
| gate_mcp_enabled | bool | GATE_MCP_ENABLED | False | env | api/acceptance_entry.py, api/mcp_metadata_routes.py, api/mcp_routes.py, api/mcp_watch_voice_work.py, api/owner_tasks.py, api/personal_product_mcp.py, infrastructure/acceptance_identity.py, personal_telegram/by_sender_worker.py, personal_telegram/work_stage.py | служебное |
| gate_personal_command_tools_enabled | bool | GATE_PERSONAL_COMMAND_TOOLS_ENABLED | False | env | api/mcp_metadata_routes.py, api/personal_command_mcp.py, personal_telegram/work_stage.py | служебное |
| gate_personal_product_bridge_token | SecretStr | GATE_PERSONAL_PRODUCT_BRIDGE_TOKEN | скрыто | env | api/mtproto_mcp.py, api/personal_event_mcp.py, api/personal_product_mcp.py | чувствительное |
| gate_personal_by_sender_bridge_token | SecretStr | GATE_PERSONAL_BY_SENDER_BRIDGE_TOKEN | скрыто | env | api/mtproto_mcp.py, api/personal_sender_mcp.py | чувствительное |
| gate_by_main_ru_username | SecretStr | GATE_BY_MAIN_RU_USERNAME | скрыто | env | personal_telegram/by_sender_worker.py | чувствительное |
| gate_by_main_ru_user_id | int &#124; None | GATE_BY_MAIN_RU_USER_ID | None | env | personal_telegram/by_sender_worker.py | служебное |
| gate_by_excluded_username | SecretStr | GATE_BY_EXCLUDED_USERNAME | скрыто | env | personal_telegram/by_sender_worker.py | чувствительное |
| gate_by_excluded_user_id | int &#124; None | GATE_BY_EXCLUDED_USER_ID | None | env | personal_telegram/by_sender_worker.py | служебное |
| gate_by_account_label | str | GATE_BY_ACCOUNT_LABEL | скрыто | env | personal_telegram/by_sender_worker.py | чувствительное |
| gate_by_main_ru_label | str | GATE_BY_MAIN_RU_LABEL | скрыто | env | personal_telegram/by_sender_worker.py | служебное |
| gate_personal_by_tools_enabled | bool | GATE_PERSONAL_BY_TOOLS_ENABLED | False | env | api/personal_product_mcp.py | служебное |
| gate_personal_group_tools_enabled | bool | GATE_PERSONAL_GROUP_TOOLS_ENABLED | False | env | api/personal_product_mcp.py | служебное |
| gate_personal_dialog_catalog_enabled | bool | GATE_PERSONAL_DIALOG_CATALOG_ENABLED | True | env | api/mcp_status.py, api/mtproto_mcp.py, api/personal_product_mcp.py | служебное |
| gate_personal_ru_history_enabled | bool | GATE_PERSONAL_RU_HISTORY_ENABLED | True | env | api/mcp_status.py, api/mtproto_mcp.py, api/personal_product_mcp.py, api/ru_group_attachment.py | служебное |
| gate_personal_ru_events_enabled | bool | GATE_PERSONAL_RU_EVENTS_ENABLED | False | env | api/personal_event_mcp.py | служебное |
| gate_personal_ru_text_enabled | bool | GATE_PERSONAL_RU_TEXT_ENABLED | True | env | api/mcp_status.py, api/mtproto_mcp.py, api/personal_product_mcp.py | служебное |
| gate_personal_owner_media_tools_enabled | bool | GATE_PERSONAL_OWNER_MEDIA_TOOLS_ENABLED | скрыто | env | api/mcp_routes.py, api/mtproto_mcp.py, api/personal_product_mcp.py | чувствительное |
| mcp_auth_mode | str | MCP_AUTH_MODE | скрыто | env | api/acceptance_entry.py, api/mcp_metadata_routes.py, api/mcp_routes.py, api/mcp_watch_voice_work.py, api/personal_command_mcp.py, api/personal_product_mcp.py, infrastructure/acceptance_identity.py, personal_telegram/by_sender_worker.py, personal_telegram/work_stage.py | служебное |
| mcp_authorization_server | str | MCP_AUTHORIZATION_SERVER | скрыто | env | api/mcp_metadata_routes.py, api/mcp_routes.py, core/mcp_oauth.py, infrastructure/acceptance_identity.py, personal_telegram/by_sender_worker.py, personal_telegram/work_stage.py | служебное |
| mcp_public_resource_url | str | MCP_PUBLIC_RESOURCE_URL | скрыто | env | api/mcp_metadata_routes.py, api/mcp_routes.py, api/personal_command_mcp.py, api/personal_product_mcp.py, core/mcp_oauth.py, infrastructure/acceptance_identity.py, infrastructure/telegram_webhook_status.py, personal_telegram/by_sender_worker.py, personal_telegram/work_stage.py | чувствительное |
| mcp_oauth_jwks_url | str | MCP_OAUTH_JWKS_URL | скрыто | env | api/mcp_metadata_routes.py, api/mcp_routes.py, core/mcp_oauth.py, personal_telegram/by_sender_worker.py, personal_telegram/work_stage.py | чувствительное |
| mcp_oauth_allowed_algorithms | str | MCP_OAUTH_ALLOWED_ALGORITHMS | скрыто | env | core/mcp_oauth.py | служебное |
| mcp_oauth_clock_skew_seconds | int | MCP_OAUTH_CLOCK_SKEW_SECONDS | 30 | env | core/mcp_oauth.py | служебное |
| mcp_oauth_workspace_claim | str | MCP_OAUTH_WORKSPACE_CLAIM | скрыто | env | api/personal_stage.py, core/mcp_oauth.py, personal_telegram/by_sender_worker.py, personal_telegram/work_stage.py | чувствительное |
| mcp_oauth_account_ids_claim | str | MCP_OAUTH_ACCOUNT_IDS_CLAIM | скрыто | env | api/acceptance_scope.py, api/personal_stage.py, core/mcp_oauth.py, personal_telegram/by_sender_worker.py, personal_telegram/work_stage.py | чувствительное |
| mcp_oauth_project_ids_claim | str | MCP_OAUTH_PROJECT_IDS_CLAIM | скрыто | env | api/acceptance_scope.py, core/mcp_oauth.py, personal_telegram/by_sender_worker.py, personal_telegram/work_stage.py | чувствительное |
| mcp_read_bearer_token | str | MCP_READ_BEARER_TOKEN | скрыто | env | api/mcp_routes.py | чувствительное |
| mcp_read_workspace_id | str | MCP_READ_WORKSPACE_ID | скрыто | env | api/mcp_routes.py | чувствительное |
| mcp_read_account_ids | str | MCP_READ_ACCOUNT_IDS | скрыто | env | api/mcp_routes.py, core/mcp_security.py | чувствительное |
| mcp_read_project_ids | str | MCP_READ_PROJECT_IDS | скрыто | env | api/mcp_routes.py, core/mcp_security.py | чувствительное |
| deployment_sha | str | RAILWAY_GIT_COMMIT_SHA | скрыто | env | api/health_routes.py, api/mcp_metadata_routes.py, api/mcp_routes.py, api/mcp_status.py, api/routes.py, api/scoped_admin.py, api/sprint14b_routes.py, api/sprint15b_routes.py, api/sprint16_raw_routes.py, api/sprint16d_clean_inbox_routes.py, api/sprint17_send_draft_routes.py, api/sprint9_routes.py, api/story_readiness.py, application/mcp_status.py, infrastructure/become_slice3_status.py, infrastructure/reply_sends.py, infrastructure/watch_voice_w1.py, personal_telegram/product_bridge.py, personal_telegram/s3_schema.py, personal_telegram/s3_stage.py | служебное |
| deployment_service | str | RAILWAY_SERVICE_NAME | скрыто | env | api/acceptance_entry.py, api/routes.py, personal_telegram/s3_schema.py | служебное |
| railway_environment_name | str &#124; None | RAILWAY_ENVIRONMENT_NAME | None | env | api/acceptance_entry.py, personal_telegram/by_enrollment_web.py, personal_telegram/s2_session_vault.py, personal_telegram/s3_schema.py | служебное |
| gate_account_ru_business_connection_id | str | GATE_ACCOUNT_RU_BUSINESS_CONNECTION_ID | скрыто | env | api/sprint14_routes.py, api/sprint14b_routes.py, application/telegram_ingress_shadow.py | чувствительное |
| gate_account_by_business_connection_id | str | GATE_ACCOUNT_BY_BUSINESS_CONNECTION_ID | скрыто | env | api/sprint14_routes.py, api/sprint14b_routes.py, application/telegram_ingress_shadow.py | чувствительное |
| gate_send_enabled | bool | GATE_SEND_ENABLED | True | env | api/mcp_metadata_routes.py, api/mtproto_mcp.py, api/owner_tasks.py, api/personal_sender_mcp.py, api/sprint14_routes.py, api/sprint14b_routes.py, api/sprint17_send_draft_routes.py, application/mcp_status.py, core/config_profiles.py, infrastructure/acceptance_run.py, infrastructure/reply_sends.py, infrastructure/sequence_notice.py, main.py | служебное |
| gate_rich_send_enabled | bool | GATE_RICH_SEND_ENABLED | False | env, production | api/mcp_metadata_routes.py, infrastructure/reply_sends.py | служебное |
| gate_rich_media_send_enabled | bool | GATE_RICH_MEDIA_SEND_ENABLED | False | env | infrastructure/reply_sends.py | служебное |
| gate_reply_media_send_enabled | bool | GATE_REPLY_MEDIA_SEND_ENABLED | True | env | infrastructure/reply_sends.py | служебное |
| gate_document_send_enabled | bool | GATE_DOCUMENT_SEND_ENABLED | False | env, production | api/mcp_routes.py, infrastructure/reply_sends.py | служебное |
| gate_audio_retention_poll | bool | GATE_AUDIO_RETENTION_POLL | False | env | main.py, worker/audio_initial.py, worker/audio_initial_wal.py | служебное |
| gate_audio_retention_permit | SecretStr | GATE_AUDIO_RETENTION_PERMIT | скрыто | env | main.py, worker/audio_initial.py, worker/audio_initial_wal.py, worker/audio_retention.py | чувствительное |
| gate_audio_restored_digest | str | GATE_AUDIO_RESTORED_DIGEST | скрыто | env | worker/audio_inventory.py, worker/audio_retention.py | чувствительное |
| gate_audio_approved_digest | str | GATE_AUDIO_APPROVED_DIGEST | скрыто | env | worker/audio_retention.py | чувствительное |
| gate_document_cleanup_enabled | bool | GATE_DOCUMENT_CLEANUP_ENABLED | True | env | main.py | служебное |
| gate_account_ru_send_enabled | bool | GATE_ACCOUNT_RU_SEND_ENABLED | скрыто | env | api/sprint14_routes.py, api/sprint14b_routes.py, api/sprint17_send_draft_routes.py, core/config_profiles.py, infrastructure/acceptance_run.py, infrastructure/reply_sends.py, infrastructure/sequence_notice.py, main.py | чувствительное |
| gate_account_by_send_enabled | bool | GATE_ACCOUNT_BY_SEND_ENABLED | скрыто | env | api/sprint14_routes.py, api/sprint14b_routes.py, api/sprint17_send_draft_routes.py, core/config_profiles.py, infrastructure/reply_sends.py | чувствительное |
| gate_telegram_worker_enabled | bool | GATE_TELEGRAM_WORKER_ENABLED | False | env | api/alpha_admin_routes.py, api/mcp_status.py, core/config_profiles.py, main.py, worker/telegram_processing.py | служебное |
| gate_alpha_connector_enabled | bool | GATE_ALPHA_CONNECTOR_ENABLED | False | env | api/alpha_admin_routes.py, api/alpha_telegram_ingress.py, api/mcp_status.py, services/telegram_alpha_webhook.py, worker/alpha_shadow.py, worker/telegram_processing.py | служебное |
| gate_beta_connector_enabled | bool | GATE_BETA_CONNECTOR_ENABLED | False | env | api/beta_telegram_ingress.py, api/mcp_agent_reads.py, infrastructure/beta_connector_binding.py, infrastructure/beta_space.py, infrastructure/beta_wedding_binding.py, main.py, services/telegram_beta_webhook.py, worker/beta_space.py, worker/telegram_processing.py | служебное |
| gate_beta_checkpoint_dispatch_enabled | bool | GATE_BETA_CHECKPOINT_DISPATCH_ENABLED | False | env | api/beta_telegram_ingress.py, worker/beta_space.py | служебное |
| gate_beta_checkpoint_github_app_id | str | GATE_BETA_CHECKPOINT_GITHUB_APP_ID | скрыто | env | api/beta_checkpoint_routes.py, api/beta_telegram_ingress.py, worker/beta_space.py | служебное |
| gate_beta_checkpoint_github_installation_id | str | GATE_BETA_CHECKPOINT_GITHUB_INSTALLATION_ID | скрыто | env | api/beta_checkpoint_routes.py, api/beta_telegram_ingress.py, worker/beta_space.py | чувствительное |
| gate_beta_checkpoint_github_private_key | SecretStr | GATE_BETA_CHECKPOINT_GITHUB_PRIVATE_KEY | скрыто | env | api/beta_checkpoint_routes.py, api/beta_telegram_ingress.py, worker/beta_space.py | чувствительное |
| gate_become_connector_enabled | bool | GATE_BECOME_CONNECTOR_ENABLED | False | env | api/become_telegram_ingress.py, infrastructure/alpha_owner_test_runtime.py, infrastructure/become_connector_binding.py, main.py, services/telegram_become_webhook.py, worker/telegram_processing.py | служебное |
| gate_aqub_receipt_signing_key | SecretStr | GATE_AQUB_RECEIPT_SIGNING_KEY | скрыто | env | infrastructure/aqub_installation.py | чувствительное |
| gate_aqub_media_forward_enabled | bool | GATE_AQUB_MEDIA_FORWARD_ENABLED | False | env | api/aqub_telegram.py | служебное |
| gate_aqub_food_media_processing_enabled | bool | GATE_AQUB_FOOD_MEDIA_PROCESSING_ENABLED | False | env | api/aqub_telegram.py | служебное |
| gate_aqub_food_media_data_gate_approved | bool | GATE_AQUB_FOOD_MEDIA_DATA_GATE_APPROVED | False | env | worker/aqub_food_media.py | служебное |
| gate_aqub_food_media_model | str | GATE_AQUB_FOOD_MEDIA_MODEL | скрыто | env | worker/aqub_food_media.py | служебное |
| gate_aqub_food_media_transcription_model | str | GATE_AQUB_FOOD_MEDIA_TRANSCRIPTION_MODEL | скрыто | env | worker/aqub_food_media.py | служебное |
| gate_beta_installation_key | str | GATE_BETA_INSTALLATION_KEY | скрыто | env | infrastructure/beta_connector_binding.py, worker/telegram_processing.py | чувствительное |
| gate_beta_shadow_worker_enabled | bool | GATE_BETA_SHADOW_WORKER_ENABLED | False | env | worker/telegram_processing.py | служебное |
| gate_beta_canary_enabled | bool | GATE_BETA_CANARY_ENABLED | False | env | worker/telegram_processing.py | служебное |
| gate_beta_model_profile | str | GATE_BETA_MODEL_PROFILE | скрыто | env | worker/beta_space.py | служебное |
| gate_beta_model_max_output_tokens | int | GATE_BETA_MODEL_MAX_OUTPUT_TOKENS | скрыто | env | worker/beta_space.py | чувствительное |
| gate_beta_model_timeout_seconds | float | GATE_BETA_MODEL_TIMEOUT_SECONDS | 30 | env | worker/beta_space.py | служебное |
| gate_beta_privacy_mode_confirmed | bool | GATE_BETA_PRIVACY_MODE_CONFIRMED | False | env | infrastructure/beta_space.py, infrastructure/beta_wedding_binding.py, worker/telegram_processing.py | служебное |
| gate_beta_katya_space_enabled | bool | GATE_BETA_KATYA_SPACE_ENABLED | False | env | infrastructure/beta_space.py, worker/telegram_processing.py | служебное |
| gate_beta_katya_space_ready | bool | GATE_BETA_KATYA_SPACE_READY | False | env | infrastructure/beta_space.py | служебное |
| gate_beta_katya_delivery_enabled | bool | GATE_BETA_KATYA_DELIVERY_ENABLED | False | env | проверить вручную | служебное |
| gate_beta_katya_chat_id | SecretStr | GATE_BETA_KATYA_CHAT_ID | скрыто | env | infrastructure/beta_space.py, worker/telegram_processing.py | чувствительное |
| gate_beta_katya_user_id | SecretStr | GATE_BETA_KATYA_USER_ID | скрыто | env | infrastructure/beta_space.py | чувствительное |
| gate_beta_katya_consent_sha256 | SecretStr | GATE_BETA_KATYA_CONSENT_SHA256 | скрыто | env | infrastructure/beta_space.py | чувствительное |
| gate_beta_group_capacity | int | GATE_BETA_GROUP_CAPACITY | 1 | env | worker/telegram_processing.py | служебное |
| gate_become_installation_key | str | GATE_BECOME_INSTALLATION_KEY | скрыто | env | проверить вручную | чувствительное |
| gate_become_shadow_worker_enabled | bool | GATE_BECOME_SHADOW_WORKER_ENABLED | False | env | worker/telegram_processing.py | служебное |
| gate_become_canary_enabled | bool | GATE_BECOME_CANARY_ENABLED | False | env | infrastructure/alpha_owner_test_runtime.py, worker/telegram_processing.py | служебное |
| gate_become_delivery_enabled | bool | GATE_BECOME_DELIVERY_ENABLED | False | env | worker/telegram_processing.py | служебное |
| gate_become_privacy_mode_confirmed | bool | GATE_BECOME_PRIVACY_MODE_CONFIRMED | False | env | infrastructure/alpha_owner_test_runtime.py, worker/telegram_processing.py | служебное |
| gate_become_group_capacity | int | GATE_BECOME_GROUP_CAPACITY | 1 | env | infrastructure/alpha_owner_test_runtime.py, worker/telegram_processing.py | служебное |
| gate_become_i4_chain_execution_enabled | bool | GATE_BECOME_I4_CHAIN_EXECUTION_ENABLED | False | env | api/mcp_status.py, worker/telegram_processing.py | служебное |
| gate_become_i4_recovery_execution_enabled | bool | GATE_BECOME_I4_RECOVERY_EXECUTION_ENABLED | False | env | api/mcp_status.py, worker/telegram_processing.py | служебное |
| gate_become_i4_recovery_max_posts | int | GATE_BECOME_I4_RECOVERY_MAX_POSTS | 0 | env | api/mcp_status.py, worker/telegram_processing.py | служебное |
| gate_become_voice_transcription_enabled | bool | GATE_BECOME_VOICE_TRANSCRIPTION_ENABLED | False | env | api/mcp_status.py, worker/telegram_processing.py | служебное |
| gate_become_voice_transcription_data_gate_approved | bool | GATE_BECOME_VOICE_TRANSCRIPTION_DATA_GATE_APPROVED | False | env | api/mcp_status.py, worker/telegram_processing.py | служебное |
| gate_become_voice_transcription_max_calls | int | GATE_BECOME_VOICE_TRANSCRIPTION_MAX_CALLS | 0 | env | api/mcp_status.py, worker/telegram_processing.py | служебное |
| gate_become_voice_transcription_model | str | GATE_BECOME_VOICE_TRANSCRIPTION_MODEL | скрыто | env | worker/telegram_processing.py | служебное |
| gate_become_voice_transcription_language | str | GATE_BECOME_VOICE_TRANSCRIPTION_LANGUAGE | скрыто | env | worker/telegram_processing.py | служебное |
| gate_become_voice_transcription_reserve_microusd_per_second | int | GATE_BECOME_VOICE_TRANSCRIPTION_RESERVE_MICROUSD_PER_SECOND | 100 | env | worker/telegram_processing.py | служебное |
| gate_become_voice_transcription_timeout_seconds | float | GATE_BECOME_VOICE_TRANSCRIPTION_TIMEOUT_SECONDS | 60 | env | worker/telegram_processing.py | служебное |
| gate_become_pilot_slice1_enabled | bool | GATE_BECOME_PILOT_SLICE1_ENABLED | False | env | worker/become_pilot_maintenance.py, worker/telegram_processing.py | служебное |
| gate_become_pilot_slice1_max_operations | int | GATE_BECOME_PILOT_SLICE1_MAX_OPERATIONS | 0 | env | worker/become_pilot_maintenance.py, worker/telegram_processing.py | служебное |
| gate_become_pilot_slice1_provider_max_calls | int | GATE_BECOME_PILOT_SLICE1_PROVIDER_MAX_CALLS | 0 | env | worker/telegram_processing.py | служебное |
| gate_become_pilot_slice2_enabled | bool | GATE_BECOME_PILOT_SLICE2_ENABLED | False | env | worker/telegram_processing.py | служебное |
| gate_become_pilot_slice2_data_gate_approved | bool | GATE_BECOME_PILOT_SLICE2_DATA_GATE_APPROVED | False | env | worker/telegram_processing.py | служебное |
| gate_become_pilot_slice2_max_operations | int | GATE_BECOME_PILOT_SLICE2_MAX_OPERATIONS | 0 | env | worker/telegram_processing.py | служебное |
| gate_become_pilot_slice2_provider_max_calls | int | GATE_BECOME_PILOT_SLICE2_PROVIDER_MAX_CALLS | 0 | env | worker/telegram_processing.py | служебное |
| gate_become_pilot_slice2_model | str | GATE_BECOME_PILOT_SLICE2_MODEL | скрыто | env | worker/telegram_processing.py | служебное |
| gate_become_pilot_slice2_max_output_tokens | int | GATE_BECOME_PILOT_SLICE2_MAX_OUTPUT_TOKENS | скрыто | env | worker/telegram_processing.py | чувствительное |
| gate_become_pilot_slice2_timeout_seconds | float | GATE_BECOME_PILOT_SLICE2_TIMEOUT_SECONDS | 30 | env | worker/telegram_processing.py | служебное |
| gate_become_pilot_slice3_enabled | bool | GATE_BECOME_PILOT_SLICE3_ENABLED | False | env | api/become_telegram_ingress.py, infrastructure/become_slice3_status.py, worker/telegram_processing.py | служебное |
| gate_become_pilot_slice3_data_gate_approved | bool | GATE_BECOME_PILOT_SLICE3_DATA_GATE_APPROVED | False | env | infrastructure/become_slice3_status.py, worker/telegram_processing.py | служебное |
| gate_become_pilot_slice3_delivery_enabled | bool | GATE_BECOME_PILOT_SLICE3_DELIVERY_ENABLED | False | env | infrastructure/become_slice3_status.py, worker/telegram_processing.py | служебное |
| gate_become_pilot_slice3_relations_enabled | bool | GATE_BECOME_PILOT_SLICE3_RELATIONS_ENABLED | False | env | infrastructure/become_slice3_status.py, worker/telegram_processing.py | служебное |
| gate_become_pilot_slice3_max_telegram_sends | int | GATE_BECOME_PILOT_SLICE3_MAX_TELEGRAM_SENDS | 0 | env | infrastructure/become_slice3_status.py, worker/telegram_processing.py | служебное |
| gate_become_pilot_slice3_max_relations_posts | int | GATE_BECOME_PILOT_SLICE3_MAX_RELATIONS_POSTS | 0 | env | infrastructure/become_slice3_status.py, worker/telegram_processing.py | служебное |
| gate_become_pilot_slice3_bot_installation_identity | str | GATE_BECOME_PILOT_SLICE3_BOT_INSTALLATION_IDENTITY | скрыто | env | worker/telegram_processing.py | чувствительное |
| gate_become_pilot_slice3_space_ref | str | GATE_BECOME_PILOT_SLICE3_SPACE_REF | скрыто | env | worker/telegram_processing.py | служебное |
| gate_become_pilot_slice3_relations_url | str | GATE_BECOME_PILOT_SLICE3_RELATIONS_URL | скрыто | env | infrastructure/become_slice3_status.py, worker/telegram_processing.py | чувствительное |
| gate_alpha_shadow_worker_enabled | bool | GATE_ALPHA_SHADOW_WORKER_ENABLED | False | env | api/alpha_admin_routes.py, api/mcp_status.py, worker/alpha_shadow.py, worker/telegram_processing.py | служебное |
| gate_alpha_canary_enabled | bool | GATE_ALPHA_CANARY_ENABLED | False | env | api/alpha_admin_routes.py, api/mcp_status.py, worker/telegram_processing.py | служебное |
| gate_alpha_group_capacity | int | GATE_ALPHA_GROUP_CAPACITY | 1 | env | api/alpha_admin_routes.py, api/mcp_status.py, worker/telegram_processing.py | служебное |
| gate_alpha_membership_replay_limit | int | GATE_ALPHA_MEMBERSHIP_REPLAY_LIMIT | 0 | env | worker/telegram_processing.py | служебное |
| gate_beta_checkpoint_oidc_enabled | bool | GATE_BETA_CHECKPOINT_OIDC_ENABLED | True | env | core/github_actions_oidc.py | служебное |
| gate_beta_checkpoint_oidc_audience | str | GATE_BETA_CHECKPOINT_OIDC_AUDIENCE | скрыто | env | core/github_actions_oidc.py | служебное |
| gate_beta_checkpoint_oidc_repository | str | GATE_BETA_CHECKPOINT_OIDC_REPOSITORY | скрыто | env | core/github_actions_oidc.py | служебное |
| gate_beta_checkpoint_oidc_repository_id | str | GATE_BETA_CHECKPOINT_OIDC_REPOSITORY_ID | скрыто | env | core/github_actions_oidc.py | служебное |
| gate_beta_checkpoint_oidc_repository_owner_id | str | GATE_BETA_CHECKPOINT_OIDC_REPOSITORY_OWNER_ID | скрыто | env | core/github_actions_oidc.py | чувствительное |
| gate_beta_checkpoint_oidc_ref | str | GATE_BETA_CHECKPOINT_OIDC_REF | скрыто | env | core/github_actions_oidc.py | служебное |
| gate_beta_checkpoint_oidc_workflow_ref | str | GATE_BETA_CHECKPOINT_OIDC_WORKFLOW_REF | скрыто | env | core/github_actions_oidc.py | служебное |
| gate_alpha_delivery_enabled | bool | GATE_ALPHA_DELIVERY_ENABLED | False | env | api/alpha_admin_routes.py, api/mcp_status.py, worker/telegram_processing.py | служебное |
| gate_alpha_privacy_mode_confirmed | bool | GATE_ALPHA_PRIVACY_MODE_CONFIRMED | False | env | api/alpha_admin_routes.py, api/mcp_status.py, worker/telegram_processing.py | служебное |
| gate_agent_bundle_root | str | GATE_AGENT_BUNDLE_ROOT | скрыто | env | infrastructure/alpha_model_preflight.py, worker/telegram_processing.py | служебное |
| gate_owner_task_grant | SecretStr | GATE_OWNER_TASK_GRANT | скрыто | env | api/mcp_routes.py, api/owner_tasks.py | чувствительное |
| openai_api_key | SecretStr | OPENAI_API_KEY | скрыто | env | api/alpha_admin_routes.py, api/mcp_status.py, api/mcp_telegram_voice.py, api/owner_one_off_transcription.py, infrastructure/alpha_model_preflight.py, infrastructure/watch_voice_operations.py, main.py, worker/alpha_transcriptions.py, worker/aqub_food_media.py, worker/beta_space.py, worker/dropbox_calls.py, worker/openai_recovery.py, worker/telegram_processing.py, worker/telegram_voice_recovery.py, worker/telegram_voice_wiring.py, worker/watch_webhook_transcription.py | чувствительное |
| openai_api_base_url | str | OPENAI_API_BASE_URL | скрыто | env | api/mcp_telegram_voice.py, api/owner_tasks.py, infrastructure/alpha_model_preflight.py, infrastructure/watch_voice_operations.py, worker/alpha_transcriptions.py, worker/aqub_food_media.py, worker/beta_space.py, worker/dropbox_calls.py, worker/openai_recovery.py, worker/telegram_processing.py, worker/telegram_voice_recovery.py, worker/telegram_voice_wiring.py, worker/watch_webhook_transcription.py | чувствительное |
| gate_universal_mayak_runtime_enabled | bool | GATE_UNIVERSAL_MAYAK_RUNTIME_ENABLED | False | env | infrastructure/universal_mayak_status.py, worker/telegram_processing.py | служебное |
| gate_universal_mayak_delivery_enabled | bool | GATE_UNIVERSAL_MAYAK_DELIVERY_ENABLED | False | env | infrastructure/universal_mayak_status.py, worker/telegram_processing.py | служебное |
| gate_universal_mayak_model_data_gate_approved | bool | GATE_UNIVERSAL_MAYAK_MODEL_DATA_GATE_APPROVED | False | env | infrastructure/universal_mayak_status.py, worker/telegram_processing.py | служебное |
| gate_universal_mayak_model_profile | str | GATE_UNIVERSAL_MAYAK_MODEL_PROFILE | скрыто | env | worker/telegram_processing.py | служебное |
| gate_universal_mayak_max_output_tokens | int | GATE_UNIVERSAL_MAYAK_MAX_OUTPUT_TOKENS | скрыто | env | worker/telegram_processing.py | чувствительное |
| gate_universal_mayak_timeout_seconds | float | GATE_UNIVERSAL_MAYAK_TIMEOUT_SECONDS | 30 | env | worker/telegram_processing.py | служебное |
| gate_archive_990_grant | str | GATE_ARCHIVE_990_GRANT | скрыто | env | main.py, worker/openai_recovery.py | чувствительное |
| gate_telegram_voice_archive_enabled | bool | GATE_TELEGRAM_VOICE_ARCHIVE_ENABLED | True | env | worker/telegram_processing.py, worker/telegram_voice_wiring.py | служебное |
| gate_telegram_voice_transcription_enabled | bool | GATE_TELEGRAM_VOICE_TRANSCRIPTION_ENABLED | False | env | api/mcp_status.py, api/mcp_telegram_voice.py, worker/openai_recovery.py, worker/telegram_processing.py, worker/telegram_voice_wiring.py | служебное |
| gate_telegram_voice_transcription_model | str | GATE_TELEGRAM_VOICE_TRANSCRIPTION_MODEL | скрыто | env | api/mcp_status.py, api/mcp_telegram_voice.py, infrastructure/watch_voice_operations.py, worker/dropbox_calls.py, worker/openai_recovery.py, worker/telegram_processing.py, worker/telegram_voice_recovery.py, worker/telegram_voice_wiring.py, worker/watch_webhook_transcription.py | служебное |
| gate_telegram_voice_reserve_microusd_per_second | int | GATE_TELEGRAM_VOICE_RESERVE_MICROUSD_PER_SECOND | 100 | env | api/mcp_telegram_voice.py, infrastructure/watch_voice_operations.py, worker/dropbox_calls.py, worker/openai_recovery.py, worker/telegram_processing.py, worker/telegram_voice_recovery.py | служебное |
| gate_telegram_voice_language | str | GATE_TELEGRAM_VOICE_LANGUAGE | скрыто | env | worker/telegram_processing.py | служебное |
| gate_dropbox_call_intake_enabled | bool | GATE_DROPBOX_CALL_INTAKE_ENABLED | False | env | api/dropbox_call_routes.py, api/mcp_status.py, main.py, worker/dropbox_calls.py | служебное |
| dropbox_call_app_key | str | DROPBOX_CALL_APP_KEY | скрыто | env | api/mcp_status.py, infrastructure/dropbox_audio.py, infrastructure/dropbox_transcription_storage.py, infrastructure/watch_voice_operations.py, main.py, worker/alpha_transcriptions.py, worker/dropbox_calls.py | чувствительное |
| dropbox_call_app_secret | SecretStr | DROPBOX_CALL_APP_SECRET | скрыто | env | api/dropbox_call_routes.py, api/mcp_status.py, infrastructure/dropbox_audio.py, infrastructure/dropbox_transcription_storage.py, infrastructure/watch_voice_operations.py, main.py, worker/alpha_transcriptions.py, worker/dropbox_calls.py | чувствительное |
| dropbox_call_refresh_token | SecretStr | DROPBOX_CALL_REFRESH_TOKEN | скрыто | env | api/mcp_status.py, infrastructure/dropbox_audio.py, infrastructure/dropbox_transcription_storage.py, infrastructure/watch_voice_operations.py, main.py, worker/alpha_transcriptions.py, worker/dropbox_calls.py | чувствительное |
| dropbox_call_account_id | str | DROPBOX_CALL_ACCOUNT_ID | скрыто | env | api/dropbox_call_routes.py, api/mcp_audio_archive.py, api/mcp_status.py, api/mcp_watch_voice_work.py, infrastructure/audio_original.py, infrastructure/dropbox_audio.py, infrastructure/dropbox_transcription_storage.py, infrastructure/watch_voice_actions.py, infrastructure/watch_voice_early_cards.py, infrastructure/watch_voice_operations.py, infrastructure/watch_voice_w1.py, main.py, worker/alpha_transcriptions.py, worker/audio_inventory.py, worker/audio_retention.py, worker/dropbox_calls.py, worker/openai_recovery.py, worker/watch_app_runner.py, worker/watch_webhook.py, worker/watch_webhook_archive.py, worker/watch_webhook_transcription.py | чувствительное |
| dropbox_call_inbox_path | str | DROPBOX_CALL_INBOX_PATH | скрыто | env | api/mcp_status.py, worker/dropbox_calls.py | чувствительное |
| gate_dropbox_call_poll_seconds | float | GATE_DROPBOX_CALL_POLL_SECONDS | 30 | env | worker/dropbox_calls.py | служебное |
| gate_watch_voice_actions_enabled | bool | GATE_WATCH_VOICE_MARK_OIDC_ENABLED | False | env, production | api/mcp_status.py, core/watch_voice_actions_oidc.py, infrastructure/watch_voice_actions.py | служебное |
| gate_watch_webhook_enabled | bool | GATE_WATCH_WEBHOOK_ENABLED | False | env | api/dropbox_call_routes.py, core/config_profiles.py, worker/watch_webhook_archive.py, worker/watch_webhook_transcription.py | служебное |
| gate_watch_mark_updates_enabled | bool | GATE_WATCH_MARK_UPDATES_ENABLED | False | env | api/mcp_audio_archive.py, core/config_profiles.py, infrastructure/watch_mark_updates.py, infrastructure/watch_voice_operations.py, worker/watch_webhook.py | служебное |
| gate_watch_mark_backfill_event_ids | SecretStr | GATE_WATCH_MARK_BACKFILL_EVENT_IDS | скрыто | env | infrastructure/watch_mark_updates.py | чувствительное |
| gate_watch_webhook_archive_enabled | bool | GATE_WATCH_WEBHOOK_ARCHIVE_ENABLED | False | env | core/config_profiles.py, infrastructure/watch_voice_early_cards.py, worker/watch_webhook_archive.py, worker/watch_webhook_transcription.py | служебное |
| gate_watch_webhook_transcription_admission | SecretStr | GATE_WATCH_WEBHOOK_TRANSCRIPTION_ADMISSION | скрыто | env | core/config_profiles.py, worker/watch_webhook_transcription.py | чувствительное |
| gate_watch_gpt_transcribe_canary | SecretStr | GATE_WATCH_GPT_TRANSCRIBE_CANARY | скрыто | env | worker/watch_webhook_transcription.py | чувствительное |
| gate_watch_voice_early_cards_only | bool | GATE_WATCH_VOICE_EARLY_CARDS_ONLY | False | env, production | infrastructure/watch_voice_actions.py | служебное |
| gate_watch_voice_early_batch_size | int | GATE_WATCH_VOICE_EARLY_BATCH_SIZE | 1 | env, production | infrastructure/watch_voice_early_cards.py | служебное |
| gate_watch_voice_w1_enabled | bool | GATE_WATCH_VOICE_W1_ENABLED | False | env | api/mcp_watch_voice_work.py, infrastructure/watch_voice_actions.py | служебное |
| gate_watch_voice_w1_admission | SecretStr | GATE_WATCH_VOICE_W1_ADMISSION | скрыто | env | infrastructure/watch_voice_w1.py | чувствительное |
| gate_watch_voice_actions_workflow_sha256 | str | GATE_WATCH_VOICE_ACTIONS_WORKFLOW_SHA256 | скрыто | env, production | core/watch_voice_actions_oidc.py, infrastructure/watch_voice_actions.py | служебное |
| gate_watch_voice_work_mcp_enabled | bool | GATE_WATCH_VOICE_WORK_MCP_ENABLED | False | env | api/mcp_watch_voice_work.py | служебное |
| gate_watch_voice_work_owner_subject | SecretStr | GATE_WATCH_VOICE_WORK_OWNER_SUBJECT | скрыто | env | api/acceptance_entry.py, api/acceptance_scope.py, api/emoji_catalog.py, api/emoji_tools.py, api/mcp_watch_voice_work.py, api/owner_tasks.py, infrastructure/acceptance_identity.py | чувствительное |
| gate_watch_voice_enabled | bool | GATE_WATCH_VOICE_ENABLED | False | env, production | api/mcp_status.py, api/mcp_watch_voice_work.py, infrastructure/watch_voice_actions.py, infrastructure/watch_voice_operations.py, main.py, worker/watch_app_runner.py, worker/watch_voice.py, worker/watch_webhook.py, worker/watch_webhook_archive.py, worker/watch_webhook_transcription.py | служебное |
| gate_watch_voice_data_gate_approved | bool | GATE_WATCH_VOICE_DATA_GATE_APPROVED | False | env | api/mcp_watch_voice_work.py, infrastructure/watch_voice_actions.py, infrastructure/watch_voice_operations.py, worker/openai_recovery.py, worker/watch_webhook_transcription.py | служебное |
| gate_watch_voice_workspace_key | str | GATE_WATCH_VOICE_WORKSPACE_KEY | скрыто | env | api/mcp_watch_voice_work.py, infrastructure/watch_voice_actions.py, infrastructure/watch_voice_operations.py, worker/openai_recovery.py | чувствительное |
| gate_watch_voice_poll_seconds | float | GATE_WATCH_VOICE_POLL_SECONDS | 30 | env | worker/watch_voice.py | служебное |
| gate_watch_voice_file_id | str | GATE_WATCH_VOICE_FILE_ID | скрыто | env | infrastructure/watch_voice_actions.py, infrastructure/watch_voice_operations.py | служебное |
| gate_watch_voice_revision | str | GATE_WATCH_VOICE_REVISION | скрыто | env | infrastructure/watch_voice_actions.py, infrastructure/watch_voice_operations.py | служебное |
| gate_mark_github_token | SecretStr | GATE_MARK_GITHUB_TOKEN | скрыто | env | infrastructure/watch_voice_actions.py, infrastructure/watch_voice_operations.py | чувствительное |
| gate_mark_github_writer | str | GATE_MARK_GITHUB_WRITER | скрыто | env | infrastructure/watch_voice_actions.py, infrastructure/watch_voice_operations.py | служебное |
| gate_alpha_model_runtime_enabled | bool | GATE_ALPHA_MODEL_RUNTIME_ENABLED | False | env | api/alpha_admin_routes.py, api/mcp_status.py, infrastructure/alpha_model_preflight.py, worker/telegram_processing.py | служебное |
| gate_alpha_model_data_gate_approved | bool | GATE_ALPHA_MODEL_DATA_GATE_APPROVED | False | env | api/alpha_admin_routes.py, api/mcp_status.py, infrastructure/alpha_model_preflight.py, worker/telegram_processing.py | служебное |
| gate_alpha_model_max_output_tokens | int | GATE_ALPHA_MODEL_MAX_OUTPUT_TOKENS | скрыто | env | worker/telegram_processing.py | чувствительное |
| gate_alpha_model_timeout_seconds | float | GATE_ALPHA_MODEL_TIMEOUT_SECONDS | 30 | env | infrastructure/alpha_model_preflight.py, worker/telegram_processing.py | служебное |
| gate_workspace_id | str | GATE_WORKSPACE_ID | скрыто | env | api/acceptance_entry.py, api/acceptance_scope.py, api/beta_telegram_ingress.py, api/dropbox_call_routes.py, api/emoji_catalog.py, api/emoji_tools.py, api/mcp_audio_archive.py, api/mcp_reply_context.py, api/mcp_status.py, api/mcp_telegram_voice.py, api/mcp_watch_voice_work.py, api/owner_tasks.py, api/sprint14b_routes.py, infrastructure/acceptance_run.py, infrastructure/audio_original.py, infrastructure/become_connector_binding.py, infrastructure/beta_connector_binding.py, infrastructure/beta_space.py, infrastructure/sequence_notice.py, infrastructure/watch_voice_actions.py, infrastructure/watch_voice_early_cards.py, infrastructure/watch_voice_operations.py, infrastructure/watch_voice_post_payment.py, infrastructure/watch_voice_recovery.py, infrastructure/watch_voice_w1.py, main.py, personal_telegram/by_sender_worker.py, personal_telegram/work_stage.py, worker/alpha_shadow.py, worker/audio_inventory.py, worker/audio_retention.py, worker/beta_space.py, worker/dropbox_calls.py, worker/openai_recovery.py, worker/telegram_processing.py, worker/telegram_voice_recovery.py, worker/watch_app_runner.py, worker/watch_webhook.py, worker/watch_webhook_archive.py, worker/watch_webhook_transcription.py | чувствительное |
| gate_reply_sequence_worker_enabled | bool | GATE_REPLY_SEQUENCE_WORKER_ENABLED | False | env | api/mcp_status.py, core/config_profiles.py, main.py, worker/reply_sequences.py | служебное |
| gate_reply_sequence_max_in_flight | int | GATE_REPLY_SEQUENCE_MAX_IN_FLIGHT | 1 | env | api/health_routes.py, api/mcp_status.py, infrastructure/reply_sends.py, worker/reply_sequences.py | служебное |
| gate_reply_sequence_poll_seconds | float | GATE_REPLY_SEQUENCE_POLL_SECONDS | 5 | env | api/health_routes.py, worker/reply_sequences.py | служебное |
| gate_reply_send_recovery_enabled | bool | GATE_REPLY_SEND_RECOVERY_ENABLED | False | env | worker/reply_send_recovery.py | служебное |
| gate_reply_send_recovery_stale_seconds | int | GATE_REPLY_SEND_RECOVERY_STALE_SECONDS | 900 | env | api/health_routes.py, worker/reply_send_recovery.py | служебное |
| gate_reply_send_recovery_limit | int | GATE_REPLY_SEND_RECOVERY_LIMIT | 100 | env | worker/reply_send_recovery.py | служебное |
