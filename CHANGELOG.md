# Changelog

## [1.0.0-rc.5](https://github.com/qvest-digital/dmf-mf-visca-ptz/compare/v1.0.0-rc.4...v1.0.0-rc.5) (2026-12-10)


### Bug Fixes

* **ui:** put the sign-out link in the top right corner of the header ([#18](https://github.com/qvest-digital/dmf-mf-visca-ptz/issues/18)) ([6027612](https://github.com/qvest-digital/dmf-mf-visca-ptz/commit/6027612a162652f4cd93545329bcf233f1c21f78))

## [1.0.0-rc.4](https://github.com/qvest-digital/dmf-mf-visca-ptz/compare/v1.0.0-rc.3...v1.0.0-rc.4) (2026-12-10)


### Features

* follow faces automatically from a face detection event stream ([#12](https://github.com/qvest-digital/dmf-mf-visca-ptz/issues/12)) ([316ae47](https://github.com/qvest-digital/dmf-mf-visca-ptz/commit/316ae478dcaf895b0973c472e3d28eb099864624))
* **ui:** grab and drag the camera with a hand in the joystick grid ([#14](https://github.com/qvest-digital/dmf-mf-visca-ptz/issues/14)) ([27ff0b5](https://github.com/qvest-digital/dmf-mf-visca-ptz/commit/27ff0b5c257d27647418b8a55bc564a68b25e843))
* **ui:** let the connect button disconnect and show only errors ([#16](https://github.com/qvest-digital/dmf-mf-visca-ptz/issues/16)) ([86f48a8](https://github.com/qvest-digital/dmf-mf-visca-ptz/commit/86f48a8a17560413e0a060aa081ca4e64a5ee1c2))


### Bug Fixes

* **ui:** fit and validate the host and port of the connection ([#15](https://github.com/qvest-digital/dmf-mf-visca-ptz/issues/15)) ([2b5f3d5](https://github.com/qvest-digital/dmf-mf-visca-ptz/commit/2b5f3d552b66fc2dbb7855dd4edcd5d8cf3dbfcc))
* **ui:** treat the pan and tilt sliders as a share of top speed ([#13](https://github.com/qvest-digital/dmf-mf-visca-ptz/issues/13)) ([953760c](https://github.com/qvest-digital/dmf-mf-visca-ptz/commit/953760cfb9e0e9cfcd298e3f5695ea84cad726db))

## [1.0.0-rc.3](https://github.com/qvest-digital/dmf-mf-visca-ptz/compare/v1.0.0-rc.2...v1.0.0-rc.3) (2026-12-09)


### Bug Fixes

* **image:** upgrade every OS package over the python base ([#11](https://github.com/qvest-digital/dmf-mf-visca-ptz/issues/11)) ([f9d6b9d](https://github.com/qvest-digital/dmf-mf-visca-ptz/commit/f9d6b9da38a9ec88a1cba45ac76d6725b7eb2f76))


### Continuous Integration

* release with the DMF Access app token ([#9](https://github.com/qvest-digital/dmf-mf-visca-ptz/issues/9)) ([d4a22cd](https://github.com/qvest-digital/dmf-mf-visca-ptz/commit/d4a22cdde476b1003de1f9f2f65aa335f323ab67))

## [1.0.0-rc.2](https://github.com/qvest-digital/dmf-mf-visca-ptz/compare/v1.0.0-rc.1...v1.0.0-rc.2) (2026-12-03)


### Dependencies

* **image:** upgrade libzstd1 over the python:3.12-slim base ([#7](https://github.com/qvest-digital/dmf-mf-visca-ptz/issues/7)) ([2853c15](https://github.com/qvest-digital/dmf-mf-visca-ptz/commit/2853c150bd198b3a74c0f08e45a396b232dbc128))


### Continuous Integration

* keep an SBOM per image and gate on fixable HIGH/CRITICAL ([#5](https://github.com/qvest-digital/dmf-mf-visca-ptz/issues/5)) ([d5322a8](https://github.com/qvest-digital/dmf-mf-visca-ptz/commit/d5322a8654ef77ad304f7340cc25e263ef198411))
* refresh the OS package layers once a day ([#8](https://github.com/qvest-digital/dmf-mf-visca-ptz/issues/8)) ([df6a46e](https://github.com/qvest-digital/dmf-mf-visca-ptz/commit/df6a46e44b94a04497cb5b80e3ef2d8965d78cba))

## [1.0.0-rc.1](https://github.com/qvest-digital/dmf-mf-visca-ptz/compare/v1.0.0-rc.0...v1.0.0-rc.1) (2026-11-11)


### Features

* sign in to the controller through OpenID Connect ([#3](https://github.com/qvest-digital/dmf-mf-visca-ptz/issues/3)) ([b878858](https://github.com/qvest-digital/dmf-mf-visca-ptz/commit/b87885843b1b967b256b8a730684094e705569ac))

## 1.0.0-rc.0 (2026-11-10)


### Features

* bind the controller to one Sony camera from the environment ([#1](https://github.com/qvest-digital/dmf-mf-visca-ptz/issues/1)) ([f13e452](https://github.com/qvest-digital/dmf-mf-visca-ptz/commit/f13e452b5c2dd34a920507755e6f54d00951c2e7))
