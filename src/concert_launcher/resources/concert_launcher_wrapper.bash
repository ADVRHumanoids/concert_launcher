#!/bin/bash

NAME=$1
CMD=$2
LOGS_DIR=${3:-/tmp}  # process output and marker files

if ! command -v ts &> /dev/null
then
    echo "ts could not be found"
else
    CMD="$CMD 2>&1 | ts '[%H:%M:%.S]'"
fi

STDOUT_FILE=$LOGS_DIR/$NAME.stdout

echo "starting process $NAME ($CMD)" >> $STDOUT_FILE

export PYTHONUNBUFFERED=1

script --append --flush --return --command "stdbuf -oL bash -ic \"$CMD\"" $STDOUT_FILE

RET=$?

echo "process exited with code $RET" >> $STDOUT_FILE

sleep 1

rm $LOGS_DIR/$NAME.STARTING || true
rm $LOGS_DIR/$NAME.KILLING || true

exit $RET