#!/bin/sh
# CodeBridge sandbox entry point (FR-V4). Usage: run.sh legacy|modern
#   /project  the project to run (read-only mount)
#   /gm       golden-master folder with seed.sql (read-only mount)
# Builds the project inside the container, loads schema.sql then seed.sql into a fresh H2 file
# database, and starts the app on port 8080: Jetty 9.4 on JDK 8 for legacy, Spring Boot on JDK 17.
set -e
KIND="$1"
DB="jdbc:h2:/tmp/gm/db;MODE=MySQL"
H2=/opt/sandbox/h2.jar

mkdir -p /work
(cd /project && tar cf - --exclude=./target .) | (cd /work && tar xf -)
cd /work
echo "SANDBOX: building $KIND project on $(java -version 2>&1 | head -1)"
mvn -q -B -DskipTests package

if [ -f src/main/resources/schema.sql ]; then
    java -cp "$H2" org.h2.tools.RunScript -url "$DB" -user sa -script src/main/resources/schema.sql
fi
java -cp "$H2" org.h2.tools.RunScript -url "$DB" -user sa -script /gm/seed.sql
PROPS="-Xmx512m -Ddb.url=$DB -Ddb.user=sa -Ddb.pass= -Daudit.file=/tmp/audit.log"

if [ "$KIND" = "legacy" ]; then
    APP=$(dirname "$(find target -mindepth 2 -maxdepth 2 -type d -name WEB-INF | head -1)")
    # A servlet container has no JAX-RS runtime: add Jersey 1.x, as a Java EE server would provide it.
    cp /opt/sandbox/jaxrs/*.jar "$APP/WEB-INF/lib/"
    echo "SANDBOX: starting Jetty"
    # H2 on the system class path, so DriverManager finds it from the webapp. Jetty logs to stderr
    # (jetty-runner otherwise picks a silent SLF4J logger).
    exec java $PROPS -Dorg.eclipse.jetty.util.log.class=org.eclipse.jetty.util.log.StdErrLog -cp /opt/sandbox/jetty-runner.jar:"$H2" org.eclipse.jetty.runner.Runner \
        --port 8080 --path / "$APP"
else
    JAR=$(ls target/*.jar | head -1)
    echo "SANDBOX: starting Spring Boot"
    exec java $PROPS -jar "$JAR" --server.port=8080 --spring.datasource.url="$DB" \
        --spring.datasource.username=sa --spring.datasource.password= --spring.sql.init.mode=never
fi
