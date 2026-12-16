# Who should answer in a group chat?

I built and maintained two AI assistants for QQ groups. Members call them 老chat (Laochat) and 哈基米 (Hakimi). Each group has its own history and vocabulary. A nickname that means one thing in one room can mean something quite different in another.

### A small interaction that mattered

If someone asks Hakimi to help with a picture, Laochat should give it time to reply. Five minutes felt long for an everyday conversation. I asked for timings from actual replies. Three directly matched Laochat replies took 5.8, 16.4 and 8.3 seconds. In a separate sample of 13 calls to Hakimi, the interval to its next recorded reply had a median of 16.4 seconds and a maximum of 33 seconds. That second measurement uses adjacent messages and is approximate.

I used those observations to shorten the maximum reservation from five minutes to one. Finishing a reply releases the reservation early. A long-running job can still finish after the minute expires while its peer takes a new topic. The live implementation also tracks which group and message a reservation belongs to.

### Try the addressing rule

From this directory, run the command below with Python 3.10 or later. It uses the standard library and runs offline.

```sh
python demo.py
python -m unittest discover -v
```

| Invented message | Expected outcome |
| --- | --- |
| 哈基米，解释一下这一页。 | Hakimi was asked to explain the page. |
| 老chat、哈基米，你们都说说。 | Both assistants were addressed. |
| 哈基米说过这个例子。 | The speaker is reporting what Hakimi said. There is no explicit addressee. |

The [parser](addressing.py) comes from the deployed bot. The examples and [checks](test_addressing.py) use invented messages. They exercise text addressing only. The running system also handles QQ-native mentions, per-group history, images and coordination between processes. A result with no explicit addressee leaves the next decision to the surrounding conversation logic.

The [offline turn-window example](turn_window.py) demonstrates the reservation once a message has an owner. Its [four checks](test_turn_window.py) replay an early finish at 12 seconds, a repeated delivery, independent rooms and two outstanding requests. This small public example uses an in-memory database during the tests. The deployed service additionally negotiates heartbeat leases and matches deliveries received by separate QQ gateways.

**A question for a group discussion.** How should an assistant respond to “Which of the two bots is faster?” Let participants predict the result before running the example. It opens a discussion about what software can infer from a name alone.
