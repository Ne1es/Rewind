"""Build-time isolation. Only the explicit QA archive replaces this flag."""
QA_BUILD = False
MANUAL_QA = False
QA_ALLOWED_PAIRS = ()  # Explicit stable account and peer IDs, supplied only for an isolated test build.
PLUGIN_NAME = "Rewind QA" if QA_BUILD else "Rewind"
STORAGE_DIRECTORY = "rewind-qa" if QA_BUILD else "rewind"
KEY_NAMESPACE = "rewind.qa.v1" if QA_BUILD else "rewind.v1"
