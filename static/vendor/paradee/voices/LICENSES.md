# The voice files in this folder

Each `<voice>-<hash>.pdn.gz` is a gzipped `.pdn` weight file for pdn (the engine in `../pv/`): a small text-to-speech student
trained to imitate one voice of Phonon-31m-en. They are new models trained on the original's speech, not Phonon's weights.

| file | voice | learned from | licence of the source |
|---|---|---|---|
| `default-*` | Wren | Phonon-31m-en speaking with its built-in voice (`default-voice.safetensors`, https://huggingface.co/gradium/phonon-31m-en). Its sound model was warm-started from Paradee v2's Heart decoder (Kokoro-82M af_heart, Apache-2.0). | Apache-2.0 |
| `everly-*`, `hadley-*`, `bryony-*`, `maeve-*`, `miles-*`, `trevor-*`, `edwin-*`, `hugh-*` | the voice of the same name | Phonon-31m-en speaking with that voice from gradium/phonon-voices (https://huggingface.co/gradium/phonon-voices, revision 0ee17205) | Apache-2.0 |

Phonon-31m-en is by Gradium and builds on Kyutai's Pocket TTS and the Mimi codec. These student models are modified works and are
released under Apache-2.0 (https://www.apache.org/licenses/LICENSE-2.0); keep the credits above when you redistribute them.

The voices are synthetic. Don't use them to impersonate a real person or to mislead listeners about who is speaking.
