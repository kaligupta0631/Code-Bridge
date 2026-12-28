# Legacy sandbox (FR-V4): JDK 8, Maven 3.9 and Jetty 9.4 (Servlet 3.1, javax namespace).
# Jersey 1.x (with the JAX-RS 1.1 API) supplies the JAX-RS runtime the generated web.xml expects;
# H2 is the seeded database.
# Built once by codebridge.sandbox.runner; each project is mounted at /project when it runs.
FROM maven:3.9-eclipse-temurin-8

ARG JETTY_VERSION=9.4.57.v20241219
ARG H2_VERSION=2.2.224
ARG JERSEY_VERSION=1.19.4

RUN mvn -q -B dependency:copy -Dartifact=org.eclipse.jetty:jetty-runner:${JETTY_VERSION} \
        -DoutputDirectory=/opt/sandbox -Dmdep.stripVersion=true \
 && mvn -q -B dependency:copy -Dartifact=com.h2database:h2:${H2_VERSION} \
        -DoutputDirectory=/opt/sandbox -Dmdep.stripVersion=true \
 && for a in jersey-core jersey-server jersey-servlet; do \
        mvn -q -B dependency:copy -Dartifact=com.sun.jersey:$a:${JERSEY_VERSION} -DoutputDirectory=/opt/sandbox/jaxrs; \
    done \
 && mvn -q -B dependency:copy -Dartifact=javax.ws.rs:jsr311-api:1.1.1 -DoutputDirectory=/opt/sandbox/jaxrs \
 && rm -rf /root/.m2/repository

COPY run.sh mvn.sh mirror-settings.xml /opt/sandbox/
RUN sed -i 's/\r$//' /opt/sandbox/*.sh
# Server mode runs the container as this user (uid 10001, the owner of the data folder), not as root.
RUN useradd --uid 10001 --create-home sandbox \
 && mkdir -p /work /home/sandbox/.m2/repository && chown -R sandbox /work /home/sandbox/.m2
EXPOSE 8080
ENTRYPOINT ["sh", "/opt/sandbox/run.sh", "legacy"]
