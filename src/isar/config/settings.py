import os
from importlib.resources import as_file, files
from typing import Any

from dotenv import load_dotenv
from pydantic import Field, ValidationInfo, field_validator
from pydantic_settings import BaseSettings, SettingsConfigDict

from robot_interface.models.robots.robot_model import RobotModel
from robot_interface.telemetry.payloads import DocumentInfo


class Settings(BaseSettings):
    # Endpoint open telemetry will export telemetry in the otlp protocol to
    OPEN_TELEMETRY_OTLP_EXPORTER_ENDPOINT: str = Field(default="http://localhost:4318")

    DATABASE_SERVER_NAME: str = Field(default="")

    DATABASE_USER: str = Field(default="")

    USE_DB: bool = Field(default=False)

    # The maximum number of pending missions
    MISSION_QUEUE_MAX_SIZE: int = Field(default=100)
    CLAIM_MISSION_TIMEOUT: float = Field(default=5.0)
    CLAIM_MISSION_MAX_RETRIES: int = Field(default=3)
    CLAIM_MISSION_MAX_JITTER: float = Field(default=0.5)
    CLAIM_MISSION_CACHE_TTL: float = Field(default=30.0)

    # Determines which robot package ISAR will attempt to import
    # Name must match with an installed python package in the local environment
    ROBOT_PACKAGE: str = Field(default="isar_robot")

    # Determines the local path in which results from missions are stored
    LOCAL_STORAGE_PATH: str = Field(default="./results")

    # Timeout in seconds for direct HTTP requests made through the RequestHandler
    REQUEST_TIMEOUT: int = Field(default=30)

    # Timeout in seconds for checking whether there is a message on a queue
    QUEUE_TIMEOUT: int = Field(default=10)

    # Timeout in seconds for an API request waiting for a previous request of the same
    # type to finish
    API_LOCK_TIMEOUT: float = Field(default=30)

    # Sleep time for while loops in the finite state machine in seconds
    # The sleep is used to throttle the system on every iteration in the loop
    FSM_SLEEP_TIME: float = Field(default=0.1)

    # Determines the number of state transitions that are kept in the log
    STATE_TRANSITIONS_LOG_LENGTH: int = Field(default=20)

    # Number of attempts to request a task status in monitor before cancelling
    REQUEST_STATUS_FAILURE_COUNTER_LIMIT: int = Field(default=3)

    # Time allocated to reconnect when failing to retrieve status due to communication
    # issues
    REQUEST_STATUS_COMMUNICATION_RECONNECT_DELAY: float = Field(default=10)

    # Number of attempts for requests to the robot interface
    ROBOT_REQUEST_ATTEMPTS_LIMIT: int = Field(default=3)

    # Number of attempts to stop the robot before giving up
    UPLOAD_FAILURE_ATTEMPTS_LIMIT: int = Field(default=10)

    # Number of attempts to stop the robot before giving up
    UPLOAD_FAILURE_MAX_WAIT: int = Field(default=60)

    # Frequency at which the mission queue is updated and published on mqtt
    MISSION_QUEUE_REFRESH_INTERVAL: float = Field(default=5.0)

    # ISAR telemetry intervals
    ROBOT_INFO_PUBLISH_INTERVAL: float = Field(default=30)
    ROBOT_API_BATTERY_POLL_INTERVAL: float = Field(default=5)
    ROBOT_API_STATUS_POLL_INTERVAL: float = Field(default=5)

    # Determines the minimum battery level the robot must have to start a mission
    # If it drops below this level it will recharge to the value set by
    # ROBOT_BATTERY_RECHARGE_THRESHOLD before starting new missions
    ROBOT_MISSION_BATTERY_START_THRESHOLD: float = Field(default=25.0)

    # Determines the minimum battery threshold to consider the robot recharged
    # and ready for more missions, after having run low on charge
    ROBOT_BATTERY_RECHARGE_THRESHOLD: float = Field(default=80.0)

    # FastAPI host
    API_HOST_VIEWED_EXTERNALLY: str = Field(default="0.0.0.0")

    # FastAPI port
    API_PORT: int = Field(default=3000)

    # Sets how many times the robot should try to return home if a return home fails
    RETURN_HOME_RETRY_LIMIT: int = Field(default=5)

    # Determines which storage modules are used by ISAR
    # Multiple storage modules can be chosen
    # Each module will be called when storing results from inspections
    # Selecting a different storage module than local may require certain access rights
    STORAGE_LOCAL_ENABLED: bool = Field(default=True)
    STORAGE_BLOB_ENABLED: bool = Field(default=False)

    # Enables optional mission camera recording supplied by the robot driver
    RECORDING_ENABLED: bool = Field(default=False)

    # Determines whether certificate based encryption will be used for the MQTT
    # communication.
    MQTT_SSL_ENABLED: bool = Field(default=True)

    # CA certificate verifying the MQTT broker. MQTT_CA_CERT is inline PEM and
    # takes precedence over MQTT_CA_CERT_PATH; unset, the bundled one is used.
    MQTT_CA_CERT_PATH: str = Field(default="")
    MQTT_CA_CERT: str = Field(default="")

    # Determines whether authentication is enabled for the API or not
    # Enabling this requires certain resources available for OAuth2 authentication
    # Currently supported authentication is Azure AD
    # (https://github.com/Intility/fastapi-azure-auth)
    AUTHENTICATION_ENABLED: bool = Field(default=True)

    # Tenant ID for the Azure tenant with your Azure Active Directory application
    AZURE_TENANT_ID: str = Field(default="3aa4a235-b6e2-48d5-9195-7fcf05b459b0")

    # Client ID for ISAR
    AZURE_CLIENT_ID: str = Field(default="fd384acd-5c1b-4c44-a1ac-d41d720ed0fe")
    # If AZURE_CLIENT_ID is set as an environment variable, overwrite this despite missing prefix.
    # This is done to avoid double config of ISAR_AZURE_CLIENT_ID and AZURE_CLIENT_ID.
    # We need the latter as an environment variable for the EnvironmentCredential method for AzureAD.
    azure_client_id_name: str = "AZURE_CLIENT_ID"
    if os.environ.get(azure_client_id_name) is not None:
        print("Using environment variable for AZURE_CLIENT_ID")
        AZURE_CLIENT_ID = os.environ[azure_client_id_name]

    # Ordered, comma-separated list of credential types used to acquire an
    # Entra-ID token for the Postgres connection. Allowed values:
    # "WorkloadIdentity", "ClientSecret". Order sets priority in the resulting
    # ChainedTokenCredential (e.g. "WorkloadIdentity,ClientSecret").
    ALLOWED_AUTH_METHODS: str = Field(default="ClientSecret")

    # OpenID Connect discovery document URL. Unset means Azure Entra ID, derived
    # from AZURE_TENANT_ID. Set it to use another provider, such as Keycloak.
    OPENID_CONFIG_URL: str | None = Field(default=None)

    # Swagger's "Authorize" button only. Validation is unaffected.
    OPENAPI_AUTHORIZATION_URL: str | None = Field(default=None)
    OPENAPI_TOKEN_URL: str | None = Field(default=None)

    # The scope Swagger requests. Entra derives the audience from the scope, hence
    # the "api://<client id>/user_impersonation" default; other providers do not.
    OPENID_SCOPE: str | None = Field(default=None)

    # MQTT username
    # The username and password is set by the MQTT broker and must be known in advance
    # The password should be set as an environment variable "MQTT_PASSWORD"
    # If the password is not set in the environment an empty string will be used
    MQTT_USERNAME: str = Field(default="isar")
    MQTT_HOST: str = Field(default="localhost")
    MQTT_PORT: int = Field(default=1883)

    # Determines whether inspections are uploaded asynchronously or get_inspections in robotinterface
    UPLOAD_INSPECTIONS_ASYNC: bool = Field(default=False)

    # URL to storage account for Azure Blob Storage
    BLOB_STORAGE_ACCOUNT_DATA: str = Field(default="")

    # Blob storage connection strings for Azure Blob Storage
    BLOB_STORAGE_CONNECTION_STRING_DATA: str = Field(default="")

    # Name of blob container in Azure Blob Storage [slimm test]
    BLOB_CONTAINER: str = Field(default="test")

    # The configuration of this section is tightly coupled with the metadata that is
    # submitted with the results once they have been uploaded.

    # Shortname of the facility the robot is operating in
    PLANT_SHORT_NAME: str = Field(default="KAA")

    # Inspection area ID
    INSPECTION_AREA_ID: str = Field(default="")

    # Name of robot
    ROBOT_NAME: str = Field(default="Placebot")

    # Unique identifier for this ISAR instance. Note that this should be a generated UUID.
    ISAR_ID: str = Field(default="00000000-0000-0000-0000-000000000000")

    # Serial number of the robot ISAR is connected to
    SERIAL_NUMBER: str = Field(default="0001")

    # Info about robot documentation
    DOCUMENTATION: list[DocumentInfo] = Field(default=[])

    # List of MQTT Topics
    TOPIC_ISAR_STATUS: str = Field(default="status", validate_default=True)
    TOPIC_ISAR_MISSION: str = Field(default="mission", validate_default=True)
    TOPIC_ISAR_MISSION_ABORTED: str = Field(
        default="aborted_mission", validate_default=True
    )
    TOPIC_ISAR_TASK: str = Field(default="task", validate_default=True)
    TOPIC_ISAR_INSPECTION_RESULT: str = Field(
        default="inspection_result", validate_default=True
    )
    TOPIC_ISAR_INSPECTION_VALUE: str = Field(
        default="inspection_value", validate_default=True
    )
    TOPIC_ISAR_ROBOT_INFO: str = Field(default="robot_info", validate_default=True)
    TOPIC_ISAR_STARTUP: str = Field(default="startup", validate_default=True)
    TOPIC_ISAR_INTERVENTION_NEEDED: str = Field(
        default="intervention_needed", validate_default=True
    )
    TOPIC_ISAR_MISSION_QUEUE: str = Field(
        default="mission_queue", validate_default=True
    )
    TOPIC_ISAR_QUEUE_UPDATED: str = Field(
        default="queue_updated", validate_default=True
    )
    TOPIC_ISAR_CLAIM_MISSION: str = Field(
        default="claim_mission", validate_default=True
    )
    TOPIC_ISAR_CLAIM_MISSION_RESPONSE: str = Field(
        default="claim_mission_response", validate_default=True
    )

    # List of MQTT Topics Expiry
    MQTT_TELEMETRY_EXPIRY: int = Field(default=10)
    MQTT_MISSION_TASK_AND_STATUS_EXPIRY: int = Field(default=86400)

    # Logging

    #   Log handlers
    # Determines which log handlers are used by ISAR
    # In general logging is configured in logging.conf
    LOG_HANDLER_LOCAL_ENABLED: bool = Field(default=True)

    DEBUG_LOG_FORMATTER: bool = Field(default=False)

    # You can set logger levels from environment variables ending with _LOG_LEVEL
    # For example, MQTT_LOG_LEVEL="DEBUG" will set the logger MQTT_LOGGER to DEBUG level
    # Handeled in log.py and only work for loggers defined in logging.conf

    REQUIRED_ROLE: str = Field(default="Mission.Control")

    @field_validator("PLANT_SHORT_NAME", "INSPECTION_AREA_ID")
    @classmethod
    def validate_mqtt_topic_segment(cls, v: str) -> str:
        if any(char in v for char in ("/", "+", "#")):
            raise ValueError("MQTT topic segments cannot contain '/', '+', or '#'")
        return v

    @field_validator(
        "TOPIC_ISAR_STATUS",
        "TOPIC_ISAR_MISSION",
        "TOPIC_ISAR_TASK",
        "TOPIC_ISAR_ROBOT_INFO",
        "TOPIC_ISAR_INSPECTION_RESULT",
        "TOPIC_ISAR_INSPECTION_VALUE",
        "TOPIC_ISAR_STARTUP",
        "TOPIC_ISAR_INTERVENTION_NEEDED",
        "TOPIC_ISAR_MISSION_ABORTED",
        "TOPIC_ISAR_MISSION_QUEUE",
        "TOPIC_ISAR_CLAIM_MISSION",
        "TOPIC_ISAR_CLAIM_MISSION_RESPONSE",
    )
    @classmethod
    def prefix_isar_topics(cls, v: Any, info: ValidationInfo) -> str:
        return f"isar/{info.data['ISAR_ID']}/{v}"

    @field_validator("TOPIC_ISAR_QUEUE_UPDATED")
    @classmethod
    def format_queue_updated_topic(cls, v: Any, info: ValidationInfo) -> str:
        isar_id = info.data.get("ISAR_ID", "")
        plant = info.data.get("PLANT_SHORT_NAME", "")
        area = info.data.get("INSPECTION_AREA_ID", "")
        return f"isar/{isar_id}/{v}/{plant}/{area}"

    @property
    def allowed_auth_methods(self) -> list[str]:
        return [m.strip() for m in self.ALLOWED_AUTH_METHODS.split(",") if m.strip()]

    model_config = SettingsConfigDict(
        env_prefix="ISAR_",
        env_file_encoding="utf-8",
        case_sensitive=True,
        extra="ignore",
    )


env = os.environ.get("ISAR_ENV")

if env == "test":
    load_dotenv(".env.test", override=True)
else:
    load_dotenv()
settings = Settings()


class RobotSettings(BaseSettings):
    def __init__(self) -> None:
        try:
            source = (
                files(f"{settings.ROBOT_PACKAGE}")
                .joinpath("config")
                .joinpath("settings.env")
            )
            with as_file(source) as eml:
                env_file = eml
        except ModuleNotFoundError:
            env_file = None
        super().__init__(_env_file=env_file)

    # ISAR steps the robot is capable of performing
    # This should be set in the robot package settings.env file
    CAPABILITIES: list[str] = Field(default=["take_image"])

    # Model of the robot which ISAR is connected to
    # This should be set in the robot package settings.env file
    ROBOT_MODEL: RobotModel = Field(default=RobotModel.Robot)  # type: ignore

    model_config = SettingsConfigDict(
        env_file_encoding="utf-8", case_sensitive=True, extra="ignore"
    )


robot_settings = RobotSettings()
