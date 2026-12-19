/*
 * Copyright 2018 Google LLC
 *
 * Licensed under the Apache License, Version 2.0 (the "License");
 * you may not use this file except in compliance with the License.
 * You may obtain a copy of the License at
 *
 *     https://www.apache.org/licenses/LICENSE-2.0
 *
 * Unless required by applicable law or agreed to in writing, software
 * distributed under the License is distributed on an "AS IS" BASIS,
 * WITHOUT WARRANTIES OR CONDITIONS OF ANY KIND, either express or implied.
 * See the License for the specific language governing permissions and
 * limitations under the License.
 */

'use strict';

const logger = require('./logger')

if (process.env.DISABLE_PROFILER) {
  logger.info("Profiler disabled.")
} else {
  logger.info("Profiler enabled.")
  require('@google-cloud/profiler').start({
    serviceContext: {
      service: 'paymentservice',
      version: '1.0.0'
    }
  });
}


// Register gRPC OTel Instrumentation for trace propagation
// before requiring ./server (which loads @grpc/grpc-js).
const { GrpcInstrumentation } = require('@opentelemetry/instrumentation-grpc');
const { registerInstrumentations } = require('@opentelemetry/instrumentation');

registerInstrumentations({
  instrumentations: [new GrpcInstrumentation()]
});

if (process.env.ENABLE_TRACING == "1") {
  logger.info("Tracing enabled.")

  const { resourceFromAttributes } = require('@opentelemetry/resources');
  const { ATTR_SERVICE_NAME } = require('@opentelemetry/semantic-conventions');
  const opentelemetry = require('@opentelemetry/sdk-node');
  const { OTLPTraceExporter } = require('@opentelemetry/exporter-trace-otlp-grpc');

  const rawCollectorAddr = (process.env.COLLECTOR_SERVICE_ADDR || process.env.OTEL_EXPORTER_OTLP_ENDPOINT || '').trim();
  const collectorUrl = rawCollectorAddr
    ? (/^https?:\/\//i.test(rawCollectorAddr) ? rawCollectorAddr : `http://${rawCollectorAddr}`)
    : '';

  if (!collectorUrl) {
    logger.warn("Tracing enabled, but COLLECTOR_SERVICE_ADDR is not set; skipping trace exporter setup.");
  } else {
    try {
      const traceExporter = new OTLPTraceExporter({ url: collectorUrl });

      const sdk = new opentelemetry.NodeSDK({
        resource: resourceFromAttributes({
          [ATTR_SERVICE_NAME]: process.env.OTEL_SERVICE_NAME || 'paymentservice',
        }),
        traceExporter: traceExporter,
      });

      sdk.start();
    } catch (err) {
      logger.warn(`Failed to initialize OpenTelemetry tracing: ${err.message}`);
    }
  }
} else {
  logger.info("Tracing disabled.")
}


const path = require('path');
const HipsterShopServer = require('./server');

const PORT = process.env['PORT'];
const PROTO_PATH = path.join(__dirname, '/proto/');

const server = new HipsterShopServer(PROTO_PATH, PORT);

server.listen();
