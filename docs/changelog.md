# Changelog

## 2026-12-04

- Fix the moderation service, which failed to start with Draupnir 3.2.0. The Draupnir snap moved its start script, and the charm now runs it from the new path.
## 2026-12-02

- Terraform: the charm and product modules accept Juju provider 1.x from 1.2 on (was 1.2.0 only), so a deployment can use provider 1.5 or later, which reads applications on Ubuntu 26.04 LTS.

## 2026-02-10

- Update tutorial and add workflow to test the tutorial using Spread.

## 2025-12-17

- Moved charm-architecture.md from Explanation to Reference category.

## 2025-11-25

- Update terraform files to attend Juju Terraform provider model_uuid requirement.

## 2025-06-23

- Add `experimental_extract_background_tasks` configuration.

## 2025-05-09

- Add safe mode option to Draupnir configuration and increase backgroundDelayMS to 1000.

## 2025-04-16

- Set `room_list_publication_rules` as allowing by default. This was changed to blocking starting from Synapse [1.126.0](https://github.com/element-hq/synapse/blob/develop/docs/upgrade.md#room-list-publication-rules-change) version.

## 2025-03-27

- Add a new configuration, `enable_media_sync_cleanup`. When enabled, and if S3
integration for media is configured, the charm will run [s3_media_upload](https://github.com/matrix-org/synapse-s3-storage-provider#regular-cleanup-job) after a successful backup to
upload local media to S3 and then clean it up locally.

## 2025-03-10

- Add Draupnir as moderation tool. See [Draupnir documentation](https://the-draupnir-project.github.io/draupnir-documentation/) for more information about the project.

## 2025-02-24

- Add Synapse Service Health Grafana dashboard.

## 2025-02-21

- Refactor Synapse Grafana dashboard.

## 2025-01-09

- Add changelog for tracking user-relevant changes.
