"""An agent's questions to the user, asked in the terminal or the session."""

from __future__ import annotations

import asyncio
import threading
from typing import TYPE_CHECKING, Any

import questionary
from rich.markup import escape

from ..ui.terminal import THEME_PRIMARY, THEME_SECONDARY

if TYPE_CHECKING:
    from .base import BaseEngineer

OTHER_OPTION = "Other (type your answer)"


class Questions:
    """Asks the user what the agent wants to know."""

    def __init__(self, engineer: BaseEngineer) -> None:
        self.engineer = engineer

    async def ask(self, questions: list[dict[str, Any]]) -> dict[str, str]:
        """Prompt the user interactively for answers to questions.

        Shared logic used by both ClaudeEngineer and CopilotEngineer.

        Args:
            questions: List of question dicts with keys: question, header, options, multiSelect

        Returns:
            Dict mapping question text to user's answer string.
        """
        from ..repl.ledger import active

        bridge = active()
        if bridge is not None:
            return await bridge.ask(questions)

        answers: dict[str, str] = {}

        self.engineer.ui.console.print()
        self.engineer.ui.console.print(f"  [{THEME_PRIMARY}]?[/{THEME_PRIMARY}] [bold white]Agent Question[/bold white]")
        self.engineer.ui.console.print()

        for q in questions:
            question_text = q.get("question", "") if isinstance(q, dict) else getattr(q, "question", "")
            header = q.get("header", "") if isinstance(q, dict) else getattr(q, "header", "")
            options = q.get("options", []) if isinstance(q, dict) else getattr(q, "options", [])
            multi_select = q.get("multiSelect", False) if isinstance(q, dict) else getattr(q, "multiSelect", False)

            if not question_text:
                continue

            if header:
                self.engineer.ui.console.print(f"  [dim]{escape(str(header))}[/dim]")

            try:
                if multi_select:
                    choices = self.option_choices(options)
                    if choices:
                        selected = await questionary.checkbox(
                            f" > {question_text}",
                            choices=choices,
                            qmark="",
                            style=questionary.Style(
                                [
                                    ("pointer", f"fg:{THEME_PRIMARY} bold"),
                                    ("highlighted", f"fg:{THEME_PRIMARY} bold"),
                                    ("selected", f"fg:{THEME_PRIMARY}"),
                                ]
                            ),
                        ).ask_async()

                        if selected is None:
                            raise KeyboardInterrupt

                        has_other = OTHER_OPTION in selected
                        labels = [self.option_field(options[s], "label") for s in selected if s != OTHER_OPTION]

                        if has_other:
                            other_text = await questionary.text(
                                "   > Your answer: ",
                                qmark="",
                                style=questionary.Style([("question", f"fg:{THEME_SECONDARY}")]),
                            ).ask_async()
                            if other_text is None:
                                raise KeyboardInterrupt
                            if other_text.strip():
                                labels.append(other_text.strip())

                        answers[question_text] = ", ".join(labels)
                    else:
                        answer = await questionary.text(
                            f" > {question_text}",
                            qmark="",
                            style=questionary.Style([("question", f"fg:{THEME_SECONDARY}")]),
                        ).ask_async()
                        if answer is None:
                            raise KeyboardInterrupt
                        answers[question_text] = answer.strip()
                else:
                    choices = self.option_choices(options)
                    if choices:
                        answer = await questionary.select(
                            f" > {question_text}",
                            choices=choices,
                            qmark="",
                            style=questionary.Style(
                                [
                                    ("pointer", f"fg:{THEME_PRIMARY} bold"),
                                    ("highlighted", f"fg:{THEME_PRIMARY} bold"),
                                ]
                            ),
                        ).ask_async()

                        if answer is None:
                            raise KeyboardInterrupt

                        if answer == OTHER_OPTION:
                            answer = await questionary.text(
                                "   > Your answer: ",
                                qmark="",
                                style=questionary.Style([("question", f"fg:{THEME_SECONDARY}")]),
                            ).ask_async()
                            if answer is None:
                                raise KeyboardInterrupt
                            answers[question_text] = answer.strip()
                        else:
                            answers[question_text] = self.option_field(options[answer], "label")
                    else:
                        answer = await questionary.text(
                            f" > {question_text}",
                            qmark="",
                            style=questionary.Style([("question", f"fg:{THEME_SECONDARY}")]),
                        ).ask_async()
                        if answer is None:
                            raise KeyboardInterrupt
                        answers[question_text] = answer.strip()

                self.engineer.ui.console.print(f"  [dim]→ {escape(str(answers[question_text]))}[/dim]")

            except KeyboardInterrupt:
                self.engineer.ui.console.print("  [dim]User cancelled question[/dim]")
                answers[question_text] = ""

        self.engineer.ui.console.print()
        return answers

    @staticmethod
    def option_field(opt: Any, field: str) -> str:
        """Get a field from an option, supporting both dict and object access."""
        if isinstance(opt, dict):
            value = opt.get(field, "")
        else:
            value = getattr(opt, field, "")
        return "" if value is None else str(value)

    @classmethod
    def option_choices(cls, options: list[Any]) -> list[questionary.Choice]:
        """Each option as "label - description", valued by its position since two can read alike, then Other. Empty
        without options."""
        choices = []
        for index, opt in enumerate(options):
            label, description = cls.option_field(opt, "label"), cls.option_field(opt, "description")
            choices.append(questionary.Choice(title=f"{label} - {description}" if description else label, value=index))
        return [*choices, questionary.Choice(title=OTHER_OPTION, value=OTHER_OPTION)] if choices else []


async def read_line(prompt: str) -> str:
    """input() on a daemon thread: after a Ctrl-C at the prompt, asyncio.run() must not wait for Enter."""
    loop = asyncio.get_running_loop()
    future: asyncio.Future[str] = loop.create_future()

    def settle(outcome: tuple[Any, Any]) -> None:
        set_outcome, value = outcome
        if not future.done():
            set_outcome(value)

    def read() -> None:
        try:
            outcome: tuple[Any, Any] = (future.set_result, input(prompt))
        except BaseException as exc:  # noqa: BLE001  # EOF or Ctrl-C, handed back to the prompt
            outcome = (future.set_exception, exc)
        try:
            loop.call_soon_threadsafe(settle, outcome)
        except RuntimeError:
            pass  # the run already ended

    threading.Thread(target=read, name="rae-follow-up", daemon=True).start()
    return await future
