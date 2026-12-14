"""Entrypoint of the separate, metadata-only diagnostic Elyx archive."""
from base_plugin import BasePlugin
from ui.settings import Text

from .route_qa import AndroidRouteBoundary, RouteProbe
from .qa_diagnostics import copy_report, show_notice


class RewindRoutePlugin(BasePlugin):
    def on_plugin_load(self):
        from android_utils import run_on_ui_thread
        previous = getattr(self, "_probe", None)
        self._probe = None
        if previous is not None:
            previous.close()
        self._cancel_pending_dialog()
        self._probe = RouteProbe(AndroidRouteBoundary(self), run_on_ui_thread)
        self._dialog_token = None
        self._cancel_dialog = None

    def create_settings(self):
        return [
            Text(text="Диагностика маршрутизации (120 с)",
                 subtext="Только обезличенные счётчики. Чтение текста и запись недоступны.",
                 on_click=lambda _: self.open_consent()),
            Text(text="Остановить диагностику", on_click=lambda _: self.stop_route()),
            Text(text="Остановить и скопировать отчёт", on_click=lambda _: self.copy_route_report()),
        ]

    @staticmethod
    def _notice(message):
        try:
            show_notice(message)
        except Exception:
            pass

    def open_consent(self):
        probe = getattr(self, "_probe", None)
        if probe is None or self._dialog_token is not None:
            return
        # Reserve the request before dispatch. Stop/reload invalidates even a
        # request whose UI callback has not begun executing.
        epoch = probe.consent_epoch()
        token = object()
        self._dialog_token = token
        def current():
            return (self._probe is probe and self._dialog_token is token and
                    probe.consent_epoch() == epoch)
        def release():
            if self._dialog_token is token:
                self._dialog_token = None
                self._cancel_dialog = None
        def display():
            if not current():
                release()
                return
            field = None
            try:
                from client_utils import get_last_fragment
                from ui.alert import AlertDialogBuilder
                from android.widget import EditText
                from android.text import InputType
                fragment = get_last_fragment()
                activity = fragment.getParentActivity() if fragment is not None else None
                if activity is None:
                    raise RuntimeError("no_activity")
                field = EditText(activity)
                field.setInputType(InputType.TYPE_CLASS_NUMBER)
                field.setSingleLine(True)
                field.setSaveEnabled(False)
                field.setImportantForAutofill(8)  # NO_EXCLUDE_DESCENDANTS
                field.setImeOptions(0x01000000)  # IME_FLAG_NO_PERSONALIZED_LEARNING
                field.setHint("Числовой ID согласившегося отправителя")
                builder = AlertDialogBuilder(activity)
                builder.set_title("Запустить диагностику на 120 секунд?")
                builder.set_message(
                    "Убедитесь, что владелец указанного аккаунта согласен. "
                    "Получатель - единственный активный аккаунт на этом устройстве. "
                    "Будут подсчитаны только попытки маршрутизации уведомлений, "
                    "без текста, имён, записей или экспорта ID. "
                    "Запись сообщений в этой сборке технически отсутствует. "
                    "Диагностику можно остановить в менеджере плагинов.")
                builder.set_view(field)
                def clear():
                    release()
                    try:
                        field.setText("")
                    except Exception:
                        pass
                def confirm(*_):
                    if not current():
                        clear()
                        return
                    try:
                        sender = str(field.getText())
                    except Exception:
                        clear()
                        self._notice("Rewind Route QA: ввод недоступен.")
                        return
                    clear()
                    started = probe.start(sender, confirmed=True, expected_epoch=epoch)
                    self._notice("Rewind Route QA: диагностика запущена на 120 секунд."
                                 if started else "Rewind Route QA: запуск отклонён. Проверьте отчёт.")
                builder.set_positive_button("Согласен, запустить", confirm)
                builder.set_negative_button("Отмена", lambda *_: clear())
                builder.set_on_dismiss_listener(lambda *_: clear())
                def cancel_dialog():
                    clear()
                    try:
                        builder.dismiss()
                    except Exception:
                        pass
                if not current():
                    clear()
                    return
                self._cancel_dialog = cancel_dialog
                builder.show()
                if not current():
                    cancel_dialog()
            except Exception:
                release()
                if field is not None:
                    try:
                        field.setText("")
                    except Exception:
                        pass
                self._notice("Rewind Route QA: диалог недоступен. Диагностика не запущена.")
        try:
            from android_utils import run_on_ui_thread
            run_on_ui_thread(display)
        except Exception:
            release()
            self._notice("Rewind Route QA: запуск недоступен.")

    def _cancel_pending_dialog(self):
        cancel = getattr(self, "_cancel_dialog", None)
        self._dialog_token = None
        self._cancel_dialog = None
        if cancel is not None:
            try:
                from android_utils import run_on_ui_thread
                run_on_ui_thread(cancel)
            except Exception:
                pass

    def stop_route(self):
        probe = getattr(self, "_probe", None)
        if probe is not None:
            probe.stop()
        self._cancel_pending_dialog()
        self._notice("Rewind Route QA: допуск событий прекращён.")

    def copy_route_report(self):
        self.stop_route()
        probe = getattr(self, "_probe", None)
        if probe is None:
            return
        try:
            copy_report(probe.report())
        except Exception:
            self._notice("Rewind Route QA: отчёт не скопирован.")
        else:
            self._notice("Rewind Route QA: отчёт скопирован.")

    def on_plugin_unload(self):
        probe = getattr(self, "_probe", None)
        self._probe = None
        if probe is not None:
            probe.close()
        self._cancel_pending_dialog()
