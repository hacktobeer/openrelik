# Copyright 2026 Google LLC
#
# Licensed under the Apache License, Version 2.0 (the "License");
# you may not use this file except in compliance with the License.
# You may obtain a copy of the License at
#
#    https://www.apache.org/licenses/LICENSE-2.0
#
# Unless required by applicable law or agreed to in writing, software
# distributed under the License is distributed on an "AS IS" BASIS,
# WITHOUT WARRANTIES OR CONDITIONS OF ANY KIND, either express or implied.
# See the License for the specific language governing permissions and
# limitations under the License.
"""Celery application and OpenTelemetry initialization for persistence worker."""

from __future__ import annotations

import os

from celery.app import Celery
from openrelik_common import telemetry

try:
    from openrelik_common.celery_utils import configure_celery_app
except ImportError:
    configure_celery_app = None

telemetry.setup_telemetry("openrelik-worker-persistence")

REDIS_URL: str = os.getenv("REDIS_URL") or "redis://localhost:6379/0"
celery: Celery = Celery(broker=REDIS_URL, backend=REDIS_URL, include=["src.tasks"])
if configure_celery_app is not None:
    configure_celery_app(celery)
telemetry.instrument_celery_app(celery)
