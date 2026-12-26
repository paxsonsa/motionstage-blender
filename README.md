<img src="docs/icon.png" width="96" alt="The MotionStage icon, a tilted frame with a level horizon">

# MotionStage for Blender

Film your Blender scene with a phone or an iPad. You see the shot live on the device, walk around to move the camera, touch things to focus on them, and every take you record turns into keyframes.

This is the add-on. The hub it starts, the protocol and the clients for other software are in [MotionStage](https://github.com/paxsonsa/MotionStage). [Filming with MotionStage](https://github.com/paxsonsa/MotionStage/blob/main/docs/filming.md) explains the app and the hub page. The iPhone and iPad app is a separate product. It is not in the App Store yet.

![Blender with the MotionStage tab open. It lists two devices, a motion base, three cameras and a car](docs/blender.jpg)

This is a real Blender and a real hub. The iPhone, the iPad and the motion base in the picture are scripts.

## Try it

You need Blender 4.2 or newer, Python, and a MotionStage package for your system. Nothing is released yet, so for now build the package with `scripts/build_sdk.py` in a MotionStage checkout next to this one. That needs Rust and [uv](https://docs.astral.sh/uv/).

```bash
scripts/build.py --install      # finds the package next door. You can also name one
```

In Blender, press N in the 3D view, open the MotionStage tab and click Start stage. Scan the code with the app. You only pair once per device.

To move any other object like a camera, select it and tick "Put on stage". To put a number on a wheel in the app, right-click it in Blender and choose "Put on MotionStage". Every take becomes a new action, and earlier takes stay in the file.

## Something to film

```bash
/Applications/Blender.app/Contents/MacOS/Blender --python examples/coast_road.py
```

That builds the car, the road and the three cameras from the picture above, and puts the car on stage. Play the scene and film it. If you have a motion base, it can follow the car. The [hardware guide](https://github.com/paxsonsa/MotionStage/tree/main/examples/hardware) shows how to connect one to an Arduino or a Raspberry Pi.

## Change it

| Folder | What is in it |
|---|---|
| `motionstage_blender/scene.py` | Reads, moves and keys Blender objects. Knows nothing about networking |
| `motionstage_blender/session.py` | The running stage. Starts the hub and moves data on Blender's main thread |
| `motionstage_blender/views.py` | Renders the live pictures |
| `motionstage_blender/ui.py` | The MotionStage tab |
| `examples/` | A scene to film |
| `tests/` | A real Blender, a real hub and a pretend phone |

```bash
scripts/build.py && scripts/run_tests.sh      # opens a Blender window for about a minute. Needs uv
```

Close heavy programs first, because two of the tests measure speed. `MOTIONSTAGE_HUB=/path/to/motionstage` runs everything with another hub.

## Known limits

- The app has only filmed Blender from the iOS simulator. Nobody has tried that with a real iPhone or iPad yet.
- The add-on has run in Blender 4.5.3 and 5.3.1, on an Apple silicon Mac only.
- The live view uses your 3D viewport's shading. Depth of field only shows in Material Preview or Rendered, while the viewport is looking through that camera.
- Heavy scenes shrink the live view to hold the frame rate. Every camera somebody watches costs Blender another render, small pictures included.
- While somebody watches, the add-on lowers Blender's viewport samples to 4. It puts your number back when they stop and before you save.
- It is not on extensions.blender.org. Their rules do not allow a compiled program like the hub inside an add-on.

## Making a release

Put the version in `motionstage_blender/blender_manifest.toml` and the MotionStage release you want inside in `.github/workflows/release.yml`. Run the tests, then push a tag like `v3.1.0`. GitHub puts the add-on for macOS, Windows and Linux into a draft release.

## License

GPL 3.0 or later, see `LICENSE`. You can use it for anything, paid work included. If you share a changed version, share its source under the GPL too. The MotionStage client and hub that end up in the finished add-on are under the Apache License 2.0.

The MotionStage name and icon are not part of that. Use them to talk about MotionStage, and pick your own if you ship a changed version.
