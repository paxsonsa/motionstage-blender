<img src="docs/icon.png" width="96" alt="MotionStage icon">

# MotionStage for Blender

This add-on connects Blender to [MotionStage](https://github.com/paxsonsa/MotionStage), an open protocol and server for virtual production. You can use an iPhone or iPad as a virtual camera in your scene, see the rendered view on the device, and record takes that become keyframes.

![Blender with the MotionStage tab open, showing two devices, a motion base, three cameras and a car](docs/blender.jpg)

*The MotionStage tab in Blender, with the coast road [example scene](#example-scene) open.*

## Features

- Control any camera in the scene from a phone or tablet, with a live view, focus, focal length and aperture.
- Tap to focus, track an object, or keep focus on a character automatically.
- Record takes. Each one becomes a new action with one key per frame, and earlier takes stay in the file.
- Move other objects and lights the same way, and change values such as a light's strength from the device.
- Use several devices at once, each on its own camera.
- Drive a motion base from an object in the scene, or change values with physical knobs.

## Installing

You need Blender 4.2 or newer. There are no packaged releases yet, so you need to build the add-on. That takes Python, [Rust](https://rustup.rs) and [uv](https://docs.astral.sh/uv/).

Clone both repositories into the same folder, then build and install the add-on:

```bash
git clone https://github.com/paxsonsa/MotionStage
git clone https://github.com/paxsonsa/motionstage-blender
(cd MotionStage && scripts/build_sdk.py)
(cd motionstage-blender && scripts/build.py --install)
```

The first command builds the hub and the Python client. The second one packages them with the add-on and installs it in Blender. Restart Blender if it was open.

The script expects Blender in the Applications folder on macOS, and `blender` on the PATH on Windows and Linux. For another location, add `--blender` with the path to the Blender executable.

The MotionStage app for iPhone and iPad is a separate product and is not on the App Store yet.

## Using it

1. Press N in the 3D viewport, open the **MotionStage** tab and click **Start stage**. This starts the hub, shares the scene's cameras with your devices and shows a QR code.
2. Scan the QR code with the app, or type the six digits. You pair each device once.
3. Move the device. The app takes the first free camera, and you can choose another one in the app.
4. Press Record on the device or in the tab. When you stop, the take is on the timeline.

To move another object, select it and tick the checkbox with its name in the tab, for example **Put Car on stage**. To control a value from the device, right-click it in Blender and choose **Put on MotionStage**. This works for single numbers of the selected object, its modifiers, its light or its camera. In Blender 4.2 to 4.5 it does not work for the inputs of a Geometry Nodes modifier.

The live view uses the shading of your 3D viewport, so switch the viewport to Rendered to see lights and sky on the device. To see depth of field, use Material Preview or Rendered, and click the camera icon in the tab to look through the camera. The [filming guide](https://github.com/paxsonsa/MotionStage/blob/main/docs/filming.md) explains the app and the hub page.

Takes are saved in a `motionstage_takes` folder next to the .blend file. Until you save the file for the first time, the add-on keeps them in Blender's user data folder and copies them when you save. If you use Save As with another folder, copy `motionstage_takes` there yourself.

### Example scene

This command creates the coast road scene from the screenshot above, with a car, three cameras and a 15 second animation. Run it in the `motionstage-blender` folder. On Windows and Linux, use the path of your Blender executable:

```bash
/Applications/Blender.app/Contents/MacOS/Blender --python examples/coast_road.py
```

The [hardware guide](https://github.com/paxsonsa/MotionStage/tree/main/examples/hardware) shows how to connect a motion base that follows the car.

## Performance

- Each camera that someone is watching is an additional render, including the small previews. The add-on lowers the resolution of the live view in heavy scenes to keep the frame rate.
- While someone is watching, Blender draws the viewport with at most 4 samples. Your setting and final renders don't change.

## Development

| Path | Contents |
|---|---|
| `motionstage_blender/scene.py` | Reads, moves and keys Blender objects |
| `motionstage_blender/session.py` | The running stage. Starts the hub and exchanges data on Blender's main thread |
| `motionstage_blender/views.py` | Renders the live view |
| `motionstage_blender/ui.py` | The MotionStage tab |
| `examples/` | Example scene |
| `tests/` | Tests that run Blender with a hub and a simulated phone |

```bash
scripts/build.py && scripts/run_tests.sh
```

The tests open a Blender window for about two minutes. Two of them measure speed, so close other heavy programs first. To test with a different hub, set `MOTIONSTAGE_HUB` to its path.

To make a release, set the version in `motionstage_blender/blender_manifest.toml` and the MotionStage release to include in `.github/workflows/release.yml`. Run the tests and push a tag such as `v3.1.0`. GitHub builds the add-on for macOS, Windows and Linux and adds it to a draft release.

## Status

The add-on is in active development. The current version is tested with Blender 5.3 on Apple silicon Macs. An earlier version was tested with 4.5. Windows and Linux support is experimental.

It is not available on extensions.blender.org, because add-ons there can't include compiled programs like the hub.

## License

The add-on is licensed under the [GPL 3.0 or later](LICENSE). You can use it for any purpose, including paid work. If you distribute a modified version, you have to make its source available under the same license. The MotionStage client and hub inside the built add-on are licensed under the Apache License 2.0.

The licenses do not cover the MotionStage name and icon.
