# Modern sandbox (FR-V4): JDK 17 and Maven 3.9 for the migrated Spring Boot 3 project.
# H2 matches the version Spring Boot 3.3 manages, and loads the same seed as the legacy run.
FROM maven:3.9-eclipse-temurin-17

ARG H2_VERSION=2.2.224

RUN mvn -q -B dependency:copy -Dartifact=com.h2database:h2:${H2_VERSION} \
        -DoutputDirectory=/opt/sandbox -Dmdep.stripVersion=true \
 && rm -rf /root/.m2/repository

COPY run.sh /opt/sandbox/run.sh
RUN sed -i 's/\r$//' /opt/sandbox/run.sh
EXPOSE 8080
ENTRYPOINT ["sh", "/opt/sandbox/run.sh", "modern"]
