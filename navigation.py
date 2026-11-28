"""Home and settings navigation for the two-button interface."""

from dataclasses import replace

HOME_ITEMS = ("WORKOUT", "SETTINGS")
SETTING_ITEMS = (
    ("BRIGHTNESS", "brightness", 10),
    ("SOUND", "sound", 1),
    ("BACK", None, 0),
)


class Navigation:
    def __init__(self):
        self.screen = "home"
        self.home_index = 0
        self.settings_index = 0
        self.editing = False
        self.select_index = 0
        self.error = None

    def button(self, event, session, settings, save):
        self.error = None
        
        # Holding the OK button anywhere puts us into standby mode.
        if event == "hold":
            session.standby()
            self.screen = "standby"
            self.editing = False
            return settings
        
        # Pressing OK in standby mode brings us back to the home page.
        if self.screen == "standby":
            if event == "ok":
                session.confirm(0)
                self.screen = "home"
            return settings

        # Change the selection based on moving forwards or backwards
        delta = -1 if event == "prev" else 1

        # Split depending on what screen we're on.
        # Home page options.
        if self.screen == "home":
            if event in ("prev", "next"):
                self.home_index = (self.home_index + delta) % len(HOME_ITEMS)
            elif event == "ok":
                self.screen = "select" if self.home_index == 0 else "settings"
                self.select_index = session.choice

        # Workout selection options.
        elif self.screen == "select":
            # Handle cycling button presses.
            if event in ("prev", "next"):
                # Update the selected index so the view updates
                self.select_index = (self.select_index + delta) % (
                    len(session.workouts) + 1
                )
                # Update the selected workout so that screen knows what's happening
                if self.select_index < len(session.workouts):
                    session.choice = self.select_index

            # Handle an OK button press.
            elif event == "ok":
                # The home button is always last, so the index is the amount of workouts.
                if self.select_index == len(session.workouts):
                    self.screen = "home"
                
                # Otherwise the user selected a workout, so switch to that screen.
                else:
                    self.screen = "workout"

        elif self.screen == "settings":
            # Logic to allow for editing settings.
            if event in ("prev", "next") and not self.editing:
                # Switch to the next setting option.
                self.settings_index = (self.settings_index + delta) % len(SETTING_ITEMS)

            elif event in ("prev", "next"):
                # Edit mode, so allow the user to change the values up or down.
                _, field, step = SETTING_ITEMS[self.settings_index]
                value = getattr(settings, field)
                value = (
                    not value if field == "sound" else round(value + delta * step, 2)
                )
                try:
                    candidate = replace(settings, **{field: value})
                    save(candidate)
                except (ValueError, OSError) as exc:
                    self.error = str(exc)
                else:
                    return candidate

            elif event == "ok":
                # OK button switches between edit and browse mode
                if SETTING_ITEMS[self.settings_index][1] is None:
                    self.screen = "home"
                else:
                    self.editing = not self.editing
        return settings
