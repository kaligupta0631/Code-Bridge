#!/bin/sh
# Server mode: run Maven on a copy of the project. Usage: mvn.sh <goals...>
#   /project  the project (read-only mount); nothing the build does can reach it
# The test counts go to the output between two markers, so no file leaves the container.
(cd /project && tar cf - --exclude=./target .) | (cd /work && tar xf -)
cd /work || exit 1
mvn -q -B "$@"
RC=$?
echo "@@SUREFIRE"
cat target/surefire-reports/*.txt 2>/dev/null | grep "^Tests run:" | head -2000
echo "@@END"
exit $RC
