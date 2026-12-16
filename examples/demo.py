from addressing import called_names


EXAMPLES = [
    ("哈基米，解释一下这一页。", "Hakimi, explain this page."),
    ("老chat、哈基米，你们都说说。", "Laochat and Hakimi, what do you both think?"),
    ("哈基米说过这个例子。", "Hakimi mentioned this example earlier."),
    ("老chat和哈基米哪个快？", "Which of the two bots is faster?"),
]


if __name__ == "__main__":
    for message, translation in EXAMPLES:
        targets = ", ".join(sorted(called_names(message))) or "no explicit addressee"
        print(f"{message}  ({translation})\n  -> {targets}")
