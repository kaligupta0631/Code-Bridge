# Modern sandbox (FR-V4): JDK 17 and Maven 3.9 for the migrated Spring Boot 3 project.
# H2 matches the version Spring Boot 3.3 manages, and loads the same seed as the legacy run.
FROM maven:3.9-eclipse-temurin-17

ARG H2_VERSION=2.2.224

RUN mvn -q -B dependency:copy -Dartifact=com.h2database:h2:${H2_VERSION} \
        -DoutputDirectory=/opt/sandbox -Dmdep.stripVersion=true \
 && rm -rf /root/.m2/repository

COPY run.sh mvn.sh mirror-settings.xml /opt/sandbox/
RUN sed -i 's/\r$//' /opt/sandbox/*.sh
# Server mode runs the container as this user (uid 10001, the owner of the data folder), not as root.
RUN useradd --uid 10001 --create-home sandbox \
 && mkdir -p /work /home/sandbox/.m2/repository && chown -R sandbox /work /home/sandbox/.m2
EXPOSE 8080
ENTRYPOINT ["sh", "/opt/sandbox/run.sh", "modern"]
