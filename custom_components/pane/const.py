"""Constants for the Pane integration."""

DOMAIN = "pane"
PLATFORMS = ["binary_sensor", "button", "media_player", "number", "select", "sensor", "switch", "text", "update"]

# /config/pane: layouts/<name>.json and modules/<name>.py live here
CONFIG_DIR = "pane"
STORAGE_KEY = "pane.screens"
STORAGE_VERSION = 1

SIGNAL_SCREEN_ADDED = "pane_screen_added"
SIGNAL_SCREEN_UPDATED = "pane_screen_updated_{}"

# recipes (recipes.py): the AI Task entity that reads recipes, and the screen a recipe opens on when none is named
RECIPE_AI_TASK = "ai_task.recipe_reader"
RECIPE_SCREEN = "kitchen"
